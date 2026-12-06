"""Movement adapter for the roast/toast show (kept apart so demo.py stays SDK-free)."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class MovementMover:
    """Plays emotions through the MovementManager and reports whether a move is running."""

    def __init__(self, movement_manager: Any) -> None:
        self.movement_manager = movement_manager
        self._moves: Any = None
        self._names: set[str] = set()
        try:
            from reachy_mini_conversation_app.tools.play_emotion import EMOTION_AVAILABLE, RECORDED_MOVES

            if EMOTION_AVAILABLE and RECORDED_MOVES is not None:
                self._moves = RECORDED_MOVES
                self._names = set(RECORDED_MOVES.list_moves())
                logger.info("Show emotions available: %d", len(self._names))
        except Exception as e:
            logger.warning("Emotion library unavailable for the show: %s", e)

    def play_emotion(self, name: str) -> bool:
        if self._moves is None or name not in self._names:
            return False
        from reachy_mini_conversation_app.dance_emotion_moves import EmotionQueueMove

        self.movement_manager.queue_move(EmotionQueueMove(name, self._moves))
        return True

    def is_busy(self) -> bool:
        """True while a dance, emotion or goto is playing (breathing does not count)."""
        from reachy_mini_conversation_app.moves import BreathingMove

        state = getattr(self.movement_manager, "state", None)
        current = getattr(state, "current_move", None)
        queued = len(getattr(self.movement_manager, "move_queue", ()) or ())
        return queued > 0 or (current is not None and not isinstance(current, BreathingMove))
