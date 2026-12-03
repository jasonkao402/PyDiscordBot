# jev_API.py
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, ClassVar

from typesafe_sdk import AsyncTypeSafeClient, Choice, Noul, Score

from config_loader import cfg, config_toml

if TYPE_CHECKING:
    from persona_db.PersonaDatabase import ChatInteraction

logger = logging.getLogger(__name__)

provider_jev = config_toml["llm_model"].get("provider_jev", "jev_local")  # Default to "jev_local" if not specified


class JevAPI:
    criteria_intent: ClassVar[dict[str, str]] = {
        "directive": "Setting rules, persona constraints, or correcting the AI's previous mistake.",
        "disclosure": "Sharing concrete personal facts, ongoing statuses, preferences, or specific life events.",
        "expressive": "Venting emotions, reacting, joking, flirting, or pure subjective bantering without new factual info.",
        "phatic": "Short greetings, acknowledgments (e.g., 'ok', 'lol'), or empty filler to keep conversation flowing.",
    }
    criteria_topic: ClassVar[dict[str, str]] = {
        "tech_work": "Coding, AI, engineering, work projects, or technical troubleshooting.",
        "entertainment": "Gaming, anime, media, streams, or recreational hobbies.",
        "life_routine": "Food, travel, physical surroundings, daily schedule, or real-world errands.",
        "venting_care": "Personal struggles, negative emotions, health/fatigue, or seeking emotional support.",
        "intimacy": "Romance, affection, relationship dynamics, or NSFW/sensual teasing.",
    }

    def __init__(self) -> None:
        self.jev_model = config_toml["api_token"][provider_jev].get("model", "")
        if not self.jev_model:  # fail here, so Jev is reported as disabled instead of failing on every turn
            msg = f"[api_token.{provider_jev}] has no model"
            raise RuntimeError(msg)
        self.jev_url = config_toml["api_token"][provider_jev].get("url", "")
        self.jev_key = (config_toml["api_token"][provider_jev].get("keys") or [""])[0]
        # typesafe-sdk zstd-compresses request bodies whenever zstd is importable (stdlib since Python 3.14);
        # the local Jev server rejects that with HTTP 415, so send uncompressed unless the provider opts in.
        compression = config_toml["api_token"][provider_jev].get("compression", False) or False
        self.client = AsyncTypeSafeClient(
            api_key=self.jev_key, model=self.jev_model, base_url=self.jev_url, compression=compression
        )

    async def cleanup(self):
        if self.client:
            await self.client.aclose()

    def _q_intent(self) -> Choice:
        return Choice(
            instructions="What is the primary communicative function of the user's message?",
            criteria=self.criteria_intent,
        )

    def _q_topic(self) -> Choice:
        return Choice(
            instructions="Which topical domain best describes the subject matter of the message?",
            criteria=self.criteria_topic,
        )

    @staticmethod
    def _q_memorable(persona_name: str, subject_name: str) -> Noul:
        return Noul(
            instructions=f"From {persona_name}'s perspective, is this message a non-repeatable, memory-worthy fact about {subject_name} or the ongoing topic?"
            "Ignore small talk, spam-like content, repetition and perishable information."
        )

    @staticmethod
    def _q_impact(persona_name: str, subject_name: str) -> Score:
        return Score(
            instructions=f"From {persona_name}'s perspective, if this knowledge about {subject_name} did not exist, "
            "how likely is a different or incorrect decision to be made in a future interaction?",
            criteria=[
                "No impact — generic knowledge the LLM already has",
                "Moderate — would get a preference or detail wrong",
                "High — would give a factually wrong answer about this person",
            ],
        )

    @staticmethod
    def _q_has_new_info() -> Noul:
        return Noul(
            instructions=(
                "Does candidate_note contain ANY new information, new event, status change "
                "(such as a plan now completed), or contradiction/negation compared to existing_memory?"
            )
        )

    @staticmethod
    def _q_status_change() -> Noul:
        return Noul(
            instructions=(
                "Does candidate_note negate, reverse, or update the status/tense of existing_memory "
                "(for example: a past plan is now done, a habit stopped, a status changed)?"
            )
        )

    async def check_note_duplicate(
        self, existing_memory: str, candidate_note: str, subject_name: str
    ) -> dict[str, float] | None:
        """Judge whether `candidate_note` adds new info or changes status relative to `existing_memory`.

        Returns {"has_new_info": float, "status_change": float} in [0, 1], or None on failure/timeout
        so callers fail open and never drop a real user update.
        """
        try:
            async with asyncio.timeout(float(cfg("memory", "jev_timeout", 10))):
                response = await self.client.system_one(
                    state={
                        "existing_memory": f"關於{subject_name}：{existing_memory}",
                        "candidate_note": candidate_note,
                    },
                    questions={
                        "has_new_info": self._q_has_new_info(),
                        "status_change": self._q_status_change(),
                    },
                )
            return {
                "has_new_info": float(response.nouls["has_new_info"].noul),
                "status_change": float(response.nouls["status_change"].noul),
            }
        except Exception as e:
            logger.warning("Jev check_note_duplicate skipped: %r", e)
            return None

    async def analyze_turn(self, user_prompt: str, reply: str, persona_name: str, subject_name: str) -> dict | None:
        """Intent, topic, memorability and decision impact of one turn in a single call.

        Never raises: Jev is an optional hint signal, so failures/timeouts return None.
        """
        try:
            async with asyncio.timeout(float(cfg("memory", "jev_timeout", 10))):
                response = await self.client.system_one(
                    state={
                        "AI companion": persona_name,
                        "user": subject_name,
                        "user_prompt": user_prompt,
                        "persona_response": reply[:150],
                    },
                    questions={
                        "intent": self._q_intent(),
                        "topic": self._q_topic(),
                        "memorable": self._q_memorable(persona_name, subject_name),
                        "decision_impact": self._q_impact(persona_name, subject_name),
                    },
                )
            return {
                "intent": response.choices["intent"].choice,
                "topic": response.choices["topic"].choice,
                "memorable": float(response.nouls["memorable"].noul),
                "decision_impact": float(response.scores["decision_impact"].score),
            }
        except Exception as e:
            logger.warning("Jev analyze_turn skipped: %r", e)
            return None

    async def gate_message(self, recent_context: dict, persona_name: str, subject_name: str) -> dict:
        response = await self.client.system_one(
            state={
                "AI companion": persona_name,
                "user": subject_name,
                "user_prompt": recent_context["u"],
                "persona_response": recent_context["a"][:150],
            },
            questions={
                "memorable": self._q_memorable(persona_name, subject_name),
                "topic": self._q_topic(),
                "decision_impact": self._q_impact(persona_name, subject_name),
            },
        )

        return {
            "memorable": response.nouls["memorable"].noul,
            "topic": response.choices["topic"].choice,
            "decision_impact": response.scores["decision_impact"].score,
        }

    async def message_intent(self, recent_context: dict, persona_name: str, subject_name: str) -> dict:
        """Determine the intent of a message using the Jev model."""
        response = await self.client.system_one(
            state={"AI companion": persona_name, "user": subject_name, "user_prompt": recent_context["u"]},
            questions={"intent": self._q_intent()},
        )
        return {"intent": response.choices["intent"].choice}


def chat_formatting(interaction: ChatInteraction) -> dict:
    """Format a chat interaction for jev scoring."""
    return {"u": interaction.user_prompt, "a": interaction.main_content}
