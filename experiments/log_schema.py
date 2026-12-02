"""Canonical v3 experiment log format: one game per JSONL line.

A run directory holds an ``experiment.json`` manifest describing the run and a
``games.jsonl`` file with one self-describing game record per line.  Derived CSV
files (``games.csv``, ``moves.csv``, ``summary.csv``) are rebuilt from the JSONL
and are never the source of truth.

Conventions enforced here:

* ``winner_side`` is ``"X"``, ``"O"`` or ``None`` (draw) and is always absolute,
  never from a subject/opponent point of view.  Legacy ``"draw"`` is accepted on
  input and mapped to ``None``, but is never produced on output.
* ``reason`` is ``"five_in_a_row"`` or ``"board_full"``.
* Moves are ``[row, col]`` and carry ``side``, ``agent`` and ``source``.
  Opening moves placed by a script use ``source="opening"`` and ``agent=None``.
* Unknown values are ``None``; they are never invented.
"""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import PurePath
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from src.config import O, X
from src.core.board import Board

SCHEMA_VERSION = 3
SIDE_NAMES = {X: "X", O: "O"}
SIDE_VALUES = {"X": X, "O": O}
SYMBOLS = {0: ".", X: "X", O: "O"}
STATS_FIELDS = ("depth", "depth_reached", "elapsed_seconds",
                "nodes_visited", "leaf_nodes", "cutoffs", "score")
MOVE_SOURCES = ("agent", "opening")
WIN_REASONS = ("five_in_a_row", "board_full")

GAME_CSV_FIELDS = (
    "run_id", "game_id", "config_id", "game_index", "pair_index", "first_side",
    "agent_x", "agent_o", "winner_side", "winner_agent", "reason", "move_count",
    "duration_seconds",
)
MOVE_CSV_FIELDS = (
    "run_id", "game_id", "config_id", "ply", "side", "agent", "source",
    "move_row", "move_col", "elapsed_seconds", "depth", "depth_reached",
    "nodes_visited", "leaf_nodes", "cutoffs", "score",
)
SUMMARY_CSV_FIELDS = (
    "run_id", "config_id", "agent", "impl", "params_json", "games", "starts",
    "wins", "draws", "losses", "win_rate", "score_rate", "ci95_low", "ci95_high",
    "avg_plies", "avg_move_seconds", "avg_nodes_per_move",
)


class SchemaError(ValueError):
    """Raised when a record cannot be represented in the v3 schema."""


# --------------------------------------------------------------------------- sides
def side_name(player: int) -> str:
    if type(player) is not int or player not in SIDE_NAMES:
        raise SchemaError("player must be X (1) or O (-1)")
    return SIDE_NAMES[player]


def side_value(name: str) -> int:
    if name not in SIDE_VALUES:
        raise SchemaError(f"side must be 'X' or 'O', got {name!r}")
    return SIDE_VALUES[name]


def other_side(name: str) -> str:
    return "O" if name == "X" else "X"


# --------------------------------------------------------------------------- agents
@dataclass
class AgentSpec:
    """Which concrete agent played, which implementation, and its parameters."""

    agent: str
    impl: str = "search"
    params: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"agent": self.agent, "impl": self.impl, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, value: "AgentSpec | Mapping[str, Any]") -> "AgentSpec":
        if isinstance(value, AgentSpec):
            return value
        if not isinstance(value, Mapping) or not value.get("agent"):
            raise SchemaError(f"player spec must be an object with 'agent': {value!r}")
        impl = value.get("impl") or "search"
        params = value.get("params") or {}
        if not isinstance(params, Mapping):
            raise SchemaError(f"player params must be an object: {params!r}")
        return cls(str(value["agent"]), str(impl), dict(params))

    def group_key(self) -> tuple[str, str, str]:
        return self.agent, self.impl, params_json(self.params)


def params_json(params: Mapping[str, Any]) -> str:
    return json.dumps(dict(sorted(params.items())), separators=(",", ":"),
                      ensure_ascii=False, default=str)


def portable_path(value: Any, keep: int = 2) -> Any:
    """Strip machine-specific prefixes so logs can be published safely.

    Absolute paths lose everything before the last ``keep`` components, and a
    home directory (``C:\\Users\\name``, ``/home/name``) is replaced entirely.
    Relative paths are returned unchanged.  ``Path`` objects become strings.
    """
    if isinstance(value, PurePath):
        value = str(value)
    if not isinstance(value, str):
        return value
    text = value.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/Users/[^/]+", text):
        return "/".join(text.split("/")[3:][-keep:]) or text
    if text.startswith("/home/") or text.startswith("/Users/"):
        parts = text.split("/")[3:]
        return "/".join(parts[-keep:]) if parts else text
    if re.match(r"^[A-Za-z]:/", text):
        return "/".join(text.split("/")[-keep:])
    return text


# --------------------------------------------------------------------------- stats
def normalize_stats(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return every ``STATS_FIELDS`` key, using None where data is unavailable."""
    stats: dict[str, Any] = {name: None for name in STATS_FIELDS}
    if not raw:
        return stats
    for name in STATS_FIELDS:
        if name in raw:
            stats[name] = raw[name]
    # Legacy aliases: benchmark bundles used short names.
    if stats["elapsed_seconds"] is None and raw.get("time_s") is not None:
        stats["elapsed_seconds"] = raw["time_s"]
    if stats["nodes_visited"] is None and raw.get("nodes") is not None:
        stats["nodes_visited"] = raw["nodes"]
    return stats


# --------------------------------------------------------------------------- moves
def make_move_record(
    *, ply: int, side: str, agent: str | None, move: Sequence[int],
    stats: Mapping[str, Any] | None = None, source: str = "agent",
) -> dict[str, Any]:
    if type(ply) is not int or ply < 1:
        raise SchemaError(f"ply must be a positive integer: {ply!r}")
    if side not in SIDE_VALUES:
        raise SchemaError(f"side must be 'X' or 'O': {side!r}")
    if source not in MOVE_SOURCES:
        raise SchemaError(f"source must be one of {MOVE_SOURCES}: {source!r}")
    if source == "opening":
        if agent is not None:
            raise SchemaError("opening moves must not name an agent")
    elif not isinstance(agent, str) or not agent:
        raise SchemaError(f"agent moves must name an agent: {agent!r}")
    if len(move) != 2 or any(type(v) is not int for v in move):
        raise SchemaError(f"move must be two integers: {move!r}")
    return {
        "ply": ply, "side": side, "agent": agent, "source": source,
        "move": [int(move[0]), int(move[1])],
        "stats": normalize_stats(stats),
    }


# --------------------------------------------------------------------------- replay
def replay_moves(
    size: int, win_length: int, moves: Sequence[Mapping[str, Any]],
) -> tuple[Board, list[str]]:
    """Apply moves in order and report every illegality instead of raising."""
    board = Board(size, win_length)
    problems: list[str] = []
    for index, move in enumerate(moves, 1):
        if board.is_terminal():
            problems.append(f"ply {index}: move after a terminal position")
            break
        try:
            side = side_value(move.get("side"))
            cell = (int(move["move"][0]), int(move["move"][1]))
        except (KeyError, IndexError, TypeError, SchemaError) as exc:
            problems.append(f"ply {index}: malformed move record ({exc})")
            break
        if not board.is_legal(cell):
            problems.append(f"ply {index}: illegal move {cell}")
            break
        board.place(cell, side)
    return board, problems


def board_rows(board: Board) -> list[str]:
    return ["".join(SYMBOLS[value] for value in row) for row in board.grid]


# --------------------------------------------------------------------------- result
def normalize_result(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Accept v3 and legacy shapes; ``"draw"`` becomes ``winner_side=None``."""
    raw = dict(raw or {})
    winner = raw.get("winner_side", raw.get("winner"))
    if isinstance(winner, str):
        winner = winner.strip()
        if winner.lower() in ("draw", "none", "null", ""):
            winner = None
        elif winner.upper() in ("X", "O"):
            winner = winner.upper()
        else:
            raise SchemaError(f"unrecognized winner value: {winner!r}")
    if winner is not None and winner not in SIDE_VALUES:
        raise SchemaError(f"winner_side must be 'X', 'O' or None: {winner!r}")

    reason = raw.get("reason")
    if reason is None:
        reason = "board_full" if winner is None else "five_in_a_row"
    if reason not in WIN_REASONS:
        raise SchemaError(f"reason must be one of {WIN_REASONS}: {reason!r}")
    if winner is None and reason != "board_full":
        raise SchemaError("a draw must have reason 'board_full'")
    if winner is not None and reason != "five_in_a_row":
        raise SchemaError("a win must have reason 'five_in_a_row'")

    winner_agent = raw.get("winner_agent")
    if isinstance(winner_agent, str) and winner_agent.lower() in ("draw", "none", "null", ""):
        winner_agent = None
    return {
        "winner_side": winner,
        "winner_agent": None if winner_agent is None else str(winner_agent),
        "reason": reason,
    }


# --------------------------------------------------------------------------- game
def make_game_record(
    *,
    run_id: str,
    game_id: str,
    config_id: str,
    board_size: int,
    win_length: int,
    players: Mapping[str, Any],
    moves: Sequence[Mapping[str, Any]],
    result: Mapping[str, Any],
    first_side: str = "X",
    game_index: int = 0,
    pair_index: int = 0,
    opening: Sequence[Sequence[int]] | None = None,
    seeds: Mapping[str, Any] | None = None,
    started_at: str | None = None,
    ended_at: str | None = None,
    duration_seconds: float | None = None,
    timing_source: str | None = None,
    final_board: Sequence[str] | None = None,
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a v3 game record, deriving ``move_count`` and ``final_board``."""
    if not run_id or not isinstance(run_id, str):
        raise SchemaError("run_id must be a non-empty string")
    if not game_id or not isinstance(game_id, str):
        raise SchemaError("game_id must be a non-empty string")
    if first_side not in SIDE_VALUES:
        raise SchemaError(f"first_side must be 'X' or 'O': {first_side!r}")

    specs = {}
    for side in ("X", "O"):
        if side not in players:
            raise SchemaError(f"players must describe both sides, missing {side}")
        specs[side] = AgentSpec.from_dict(players[side]).to_dict()

    move_records = [dict(move) for move in moves]
    replay_board, _ = replay_moves(board_size, win_length, move_records)
    if final_board is None:
        final_board = board_rows(replay_board)
    else:
        final_board = [str(row) for row in final_board]
        if len(final_board) != board_size:
            raise SchemaError(f"final_board must have {board_size} rows")

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "game",
        "run_id": run_id,
        "game_id": game_id,
        "config_id": config_id,
        "game_index": int(game_index),
        "pair_index": int(pair_index),
        "board": {"size": int(board_size), "win_length": int(win_length)},
        "players": specs,
        "first_side": first_side,
        "opening": [list(map(int, cell)) for cell in (opening or [])],
        "seeds": dict(seeds or {}),
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "timing_source": timing_source,
        "result": normalize_result(result),
        "move_count": len(move_records),
        "final_board": final_board,
        "moves": move_records,
        "provenance": dict(provenance or {}),
    }


# --------------------------------------------------------------------------- validation
def validate_game(record: Mapping[str, Any]) -> list[str]:
    """Return a list of human-readable problems; an empty list means valid."""
    problems: list[str] = []
    if record.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}")
    if record.get("record_type") != "game":
        problems.append("record_type must be 'game'")
    for key in ("run_id", "game_id", "config_id"):
        if not isinstance(record.get(key), str) or not record.get(key):
            problems.append(f"{key} must be a non-empty string")

    board_meta = record.get("board") or {}
    size, win_length = board_meta.get("size"), board_meta.get("win_length")
    if type(size) is not int or type(win_length) is not int:
        problems.append("board must contain integer size and win_length")
        return problems

    players = record.get("players") or {}
    agent_names = set()
    for side in ("X", "O"):
        spec = players.get(side)
        if not isinstance(spec, Mapping) or not spec.get("agent"):
            problems.append(f"players.{side} must name an agent")
        else:
            agent_names.add(str(spec["agent"]))

    first_side = record.get("first_side")
    if first_side not in SIDE_VALUES:
        problems.append("first_side must be 'X' or 'O'")

    moves = record.get("moves")
    if not isinstance(moves, list):
        problems.append("moves must be a list")
        return problems
    if record.get("move_count") != len(moves):
        problems.append("move_count does not match len(moves)")

    expected_side = first_side if first_side in SIDE_VALUES else "X"
    for index, move in enumerate(moves, 1):
        if not isinstance(move, Mapping):
            problems.append(f"ply {index}: move record must be an object")
            continue
        if move.get("ply") != index:
            problems.append(f"ply {index}: ply is {move.get('ply')!r}")
        if move.get("side") != expected_side:
            problems.append(
                f"ply {index}: side {move.get('side')!r} does not follow {expected_side}"
            )
        expected_side = other_side(expected_side)
        source = move.get("source")
        if source not in MOVE_SOURCES:
            problems.append(f"ply {index}: invalid source {source!r}")
        elif source == "opening":
            if move.get("agent") is not None:
                problems.append(f"ply {index}: opening move names an agent")
        elif move.get("agent") not in agent_names:
            problems.append(f"ply {index}: agent {move.get('agent')!r} not in players")
        stats = move.get("stats")
        if not isinstance(stats, Mapping) or set(stats) != set(STATS_FIELDS):
            problems.append(f"ply {index}: stats must contain exactly {STATS_FIELDS}")

    replay_board, replay_problems = replay_moves(size, win_length, moves)
    problems.extend(replay_problems)

    try:
        result = normalize_result(record.get("result"))
    except SchemaError as exc:
        problems.append(str(exc))
        result = None

    if result is not None:
        actual = replay_board.winner()
        actual_side = None if actual is None else SIDE_NAMES[actual]
        if actual_side != result["winner_side"]:
            problems.append(
                f"result.winner_side {result['winner_side']!r} does not match "
                f"the replayed board ({actual_side!r})"
            )
        if result["winner_side"] is None and not replay_board.is_full():
            problems.append("draw recorded before the board was full")
        if result["winner_side"] is not None and result["winner_agent"] is not None:
            winner_spec = players.get(result["winner_side"]) or {}
            if result["winner_agent"] != winner_spec.get("agent"):
                problems.append("result.winner_agent does not match the winning side")
        final_board = record.get("final_board")
        if final_board is not None and list(final_board) != board_rows(replay_board):
            problems.append("final_board does not match the replayed board")
    return problems


def validate_manifest(manifest: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    if manifest.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}")
    if manifest.get("record_type") != "manifest":
        problems.append("record_type must be 'manifest'")
    if not manifest.get("run_id"):
        problems.append("run_id is required")
    board = manifest.get("board") or {}
    if type(board.get("size")) is not int or type(board.get("win_length")) is not int:
        problems.append("board must contain integer size and win_length")
    conditions = manifest.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        problems.append("conditions must be a non-empty list")
    else:
        for condition in conditions:
            if not condition.get("config_id"):
                problems.append("every condition needs a config_id")
            players = condition.get("players") or {}
            for slot in ("A", "B"):
                if not isinstance(players.get(slot), Mapping):
                    problems.append(f"condition players.{slot} is required")
    if manifest.get("planned_games") is not None and manifest.get("completed_games") is not None:
        if int(manifest["completed_games"]) > int(manifest["planned_games"]):
            problems.append("completed_games cannot exceed planned_games")
    return problems


# --------------------------------------------------------------------------- CSV
def sanitize_manifest(manifest: dict) -> dict:
    """Rewrite machine-specific paths so the manifest can be published."""
    manifest = sanitize_paths(manifest)
    provenance = manifest.get("provenance")
    if isinstance(provenance, dict):
        for holder in (provenance, provenance.get("original")):
            if isinstance(holder, dict) and isinstance(holder.get("command"), str):
                # Command lines embed the local checkout path.
                holder["command"] = re.sub(
                    r"[A-Za-z]:[\\/][^\"']*?run_benchmarks\.py", "run_benchmarks.py",
                    holder["command"])
    return manifest


def sanitize_paths(value: Any) -> Any:
    """Recursively apply :func:`portable_path` to every string in a structure."""
    if isinstance(value, dict):
        return {key: sanitize_paths(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_paths(item) for item in value]
    return portable_path(value)


def wilson_interval(wins: int, games: int, z: float = 1.96) -> tuple[float, float]:
    if games <= 0:
        return 0.0, 0.0
    p = wins / games
    denominator = 1 + z * z / games
    center = (p + z * z / (2 * games)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * games)) / games) / denominator
    return max(0.0, center - margin), min(1.0, center + margin)


def game_csv_row(record: Mapping[str, Any]) -> dict[str, Any]:
    players = record.get("players") or {}
    result = record.get("result") or {}
    return {
        "run_id": record.get("run_id", ""),
        "game_id": record.get("game_id", ""),
        "config_id": record.get("config_id", ""),
        "game_index": record.get("game_index"),
        "pair_index": record.get("pair_index"),
        "first_side": record.get("first_side"),
        "agent_x": (players.get("X") or {}).get("agent"),
        "agent_o": (players.get("O") or {}).get("agent"),
        "winner_side": result.get("winner_side"),
        "winner_agent": result.get("winner_agent"),
        "reason": result.get("reason"),
        "move_count": record.get("move_count"),
        "duration_seconds": record.get("duration_seconds"),
    }


def move_csv_rows(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for move in record.get("moves") or []:
        stats = move.get("stats") or {}
        rows.append({
            "run_id": record.get("run_id", ""),
            "game_id": record.get("game_id", ""),
            "config_id": record.get("config_id", ""),
            "ply": move.get("ply"),
            "side": move.get("side"),
            "agent": move.get("agent"),
            "source": move.get("source"),
            "move_row": (move.get("move") or [None, None])[0],
            "move_col": (move.get("move") or [None, None])[1],
            "elapsed_seconds": stats.get("elapsed_seconds"),
            "depth": stats.get("depth"),
            "depth_reached": stats.get("depth_reached"),
            "nodes_visited": stats.get("nodes_visited"),
            "leaf_nodes": stats.get("leaf_nodes"),
            "cutoffs": stats.get("cutoffs"),
            "score": stats.get("score"),
        })
    return rows


def summary_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per (config_id, agent group).

    If a config plays the same agent configuration on both sides, its rows are
    split per side and labelled ``agent@X`` / ``agent@O`` so no games are lost.
    """
    records = list(records)
    config_players: dict[str, set[tuple[str, str, str]]] = {}
    for record in records:
        config_id = str(record.get("config_id", ""))
        players = record.get("players") or {}
        for side in ("X", "O"):
            spec = AgentSpec.from_dict(players.get(side) or {})
            config_players.setdefault(config_id, set()).add(spec.group_key())

    mirrored = {config_id for config_id, groups in config_players.items() if len(groups) == 1}

    buckets: dict[tuple[str, str, str, str], list[tuple[Mapping[str, Any], str]]] = {}
    for record in records:
        config_id = str(record.get("config_id", ""))
        players = record.get("players") or {}
        for side in ("X", "O"):
            spec = AgentSpec.from_dict(players.get(side) or {})
            agent = f"{spec.agent}@{side}" if config_id in mirrored else spec.agent
            key = (config_id, agent, spec.impl, params_json(spec.params))
            buckets.setdefault(key, []).append((record, side))

    rows = []
    for (config_id, agent, impl, params), entries in buckets.items():
        games = [record for record, _ in entries]
        count = len(games)
        wins = draws = starts = 0
        think_seconds = 0.0
        nodes = 0.0
        agent_moves = 0
        for record, side in entries:
            result = record.get("result") or {}
            if result.get("winner_side") == side:
                wins += 1
            elif result.get("winner_side") is None:
                draws += 1
            if record.get("first_side") == side:
                starts += 1
            for move in record.get("moves") or []:
                if move.get("side") != side or move.get("source") != "agent":
                    continue
                stats = move.get("stats") or {}
                agent_moves += 1
                if stats.get("elapsed_seconds") is not None:
                    think_seconds += float(stats["elapsed_seconds"])
                if stats.get("nodes_visited") is not None:
                    nodes += float(stats["nodes_visited"])
        low, high = wilson_interval(wins, count)
        avg_plies = sum(record.get("move_count", 0) for record in games) / count
        rows.append({
            "run_id": games[0].get("run_id", ""),
            "config_id": config_id,
            "agent": agent,
            "impl": impl,
            "params_json": params,
            "games": count,
            "starts": starts,
            "wins": wins,
            "draws": draws,
            "losses": count - wins - draws,
            "win_rate": round(wins / count, 4),
            "score_rate": round((wins + 0.5 * draws) / count, 4),
            "ci95_low": round(low, 4),
            "ci95_high": round(high, 4),
            "avg_plies": round(avg_plies, 2),
            "avg_move_seconds": round(think_seconds / agent_moves, 6) if agent_moves else None,
            "avg_nodes_per_move": round(nodes / agent_moves, 1) if agent_moves else None,
        })
    return rows


# --------------------------------------------------------------------------- io
def read_jsonl(path: Path) -> list[dict[str, Any]]:
    records = []
    with Path(path).open(encoding="utf-8") as source:
        for line in source:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def write_csv(path: Path, rows: Sequence[Mapping[str, Any]], fieldnames: Sequence[str]) -> Path:
    path = Path(path)
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(fieldnames))
        writer.writeheader()
        writer.writerows(rows)
    return path


class RunWriter:
    """Append-only writer that keeps completed games safe if a run is interrupted."""

    def __init__(self, run_dir: Path, manifest: Mapping[str, Any], *, resume: bool = True):
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.manifest = dict(manifest)
        self.manifest.setdefault("schema_version", SCHEMA_VERSION)
        self.manifest.setdefault("record_type", "manifest")
        self.games_path = self.run_dir / "games.jsonl"
        self.records: list[dict[str, Any]] = []
        if resume and self.games_path.exists():
            self.records = read_jsonl(self.games_path)
        self._handle = None

    def __enter__(self) -> "RunWriter":
        self._handle = self.games_path.open("a", encoding="utf-8")
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def append(self, record: Mapping[str, Any]) -> None:
        problems = validate_game(record)
        if problems:
            raise SchemaError("; ".join(problems))
        if self._handle is None:
            raise SchemaError("RunWriter must be used as a context manager")
        self._handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._handle.flush()
        self.records.append(dict(record))

    def finalize(self) -> dict[str, Path]:
        """Write the manifest and the derived CSV files (JSONL is the source)."""
        manifest = dict(self.manifest)
        manifest["completed_games"] = len(self.records)
        problems = validate_manifest(manifest)
        if problems:
            raise SchemaError("; ".join(problems))
        manifest_path = self.run_dir / "experiment.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        paths = {
            "manifest": manifest_path,
            "games_jsonl": self.games_path,
            "games_csv": write_csv(self.run_dir / "games.csv",
                                   [game_csv_row(r) for r in self.records], GAME_CSV_FIELDS),
            "moves_csv": write_csv(self.run_dir / "moves.csv",
                                   [row for r in self.records for row in move_csv_rows(r)],
                                   MOVE_CSV_FIELDS),
            "summary_csv": write_csv(self.run_dir / "summary.csv",
                                     summary_rows(self.records), SUMMARY_CSV_FIELDS),
        }
        return paths
