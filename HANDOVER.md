# Handover

**Updated:** 2026-12-12

## State

- Towers parse in both ID formats and `tower_taken` fires on enemy outer/inner towers only (confirmed on the
  2026-11-22 21:30 game). Build stability (fed latch, undo guard, order keeper) is in since `a744587`.
- Missing results: when `GameEnd` never reaches the poll, `infer_result` (`tools/live.py`) calls the game from both
  nexus turrets of one side falling in the last `NEXUS_END_WINDOW_S`; surrenders stay `None`. `finish` logs
  `game end: GameEnd seen|missed, result …` (`bf708b0`).
- Shen builds (2026-12-12): the guide's Full Immortal set (Sunfire, Mercury's, Kaenic, Unending, Visage, Warmog's) is
  the default (`shen/build.md`); with a lockdown or % max-HP champion (`no_warmogs`) the picker takes the Riftmaker set
  (Version 2). Why: in 9 logged games Warmog's was never bought, because the old picker never matched that path and its
  swap lost to Thornmail. Replay of those 9 comps (names only): Full Immortal 6, Riftmaker set 1, Heavy magic 2.
  Thornmail is a swap over Warmog's (or over Riftmaker in the Riftmaker set). Over Warmog's it needs 2+ basic-attack
  carriers or a SNOWBALLING healer or carrier (`filter_swaps`); the loose "any healer" gate offered it in 5 of those 6
  games, now 2 (names-only replay). Titanic stays in Vs
  tanks and Split push (the guide: only after 3 core items, "I will always choose any other"). Flash/Ignite stays (the
  top quest grants TP anyway). Not yet seen in a live game. Pushed `f6f588c` first used a "≤1 hard CC" test; it was
  mine, not the guide's, and is gone.
- Game end check (2026-12-12): the only `None` since 12-03 (Sivir, 12-02 16:41, last poll 26:26) had no turret
  events in its last minute, so probably a surrender; `NEXUS_END_WINDOW_S` left at 60.
- Jay's rule since 2026-11-22: commit and push finished work once `python tests/run.py` passes (in the local `CLAUDE.md`).

## Next (after Jay's next game)

0. After the next Shen game: the log's first `response` build should be the Full Immortal set (Riftmaker set only vs a
   lockdown or % max-HP champion). Thornmail should replace Warmog's only against 2+ basic-attack carriers or a fed
   healer, not Kaenic or Unending. Churn re-measure (item 3) is overdue.

1. `grep "game end:" tools/leeg.log`: if a game ended on the nexus but still saved `None`, widen `NEXUS_END_WINDOW_S`
   or find why the last polls dropped.
2. Quest TP: the 40-min 21:30 game logged `summoner spells:` only at 0:00, so Unleashed TP probably doesn't show as a
   spell change. After a top game that completes the quest, look for it elsewhere in `allgamedata` (active player,
   abilities). If found, tell the coach when TP is up (user message, not system prompt) and replace the "13-14 min"
   estimate in `macro.md`.
3. About 2026-11-29: re-measure build churn against the baseline (181 item-set changes, 28 games with an undo, 25 pure
   reorders across `tools/leeg.log*`, Oct 29 to Nov 22). Split the logs into games at `new game started` /
   `game saved`, then diff consecutive `response trigger=… build=[…]` lists.

## Not code

- API credits ran out about 12 times in a month, killing coaching for those games. Top up or set auto-reload.
- The coach error `TypeError: 'NoneType' object is not iterable` (Nov 8) is unexplained; coach errors now log a
  traceback, so check the log if it recurs.

## Decided

- Warmog's (Full Immortal) is Shen's default, Riftmaker set only vs lockdown or % max-HP champions (Jay, 2026-12-12): the
  guide lists Full Immortal first and gives Warmog's no CC condition.
- Thornmail over Warmog's follows the guide's wording: basic-attack champions, not any healer (Jay, 2026-12-12).
- Thornmail as a fixed slot-5 item stays reverted (`a0cff1f`); don't suggest it again unprompted. The swap is separate.
