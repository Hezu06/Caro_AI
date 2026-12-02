"""Chạy thực nghiệm đối kháng và ghi log theo schema v3 (JSONL + manifest + CSV).

Mỗi lần chạy tạo một thư mục::

    logs/experiments/run_<thời gian>_seed<seed>/
      experiment.json   manifest: bot, điều kiện, môi trường, chế độ seed
      games.jsonl       một ván một dòng (nguồn dữ liệu chính, flush từng ván)
      games.csv         dẫn xuất: một dòng một ván
      moves.csv         dẫn xuất: một dòng một nước
      summary.csv       dẫn xuất: một dòng mỗi (cấu hình, bot)

Định dạng và quy ước chi tiết ở :mod:`experiments.log_schema`.

CÁCH KHAI BÁO CẶP ĐẤU: ``--match "<bot A> vs <bot B>"`` (viết được nhiều lần)
  bot = <tên>[:<tham số>=<giá trị>,...]   tên: random | minimax | alphabeta | mcts | mcts_heuristic
  Nhiều giá trị bằng dấu ``|`` để quét lưới (tích Descartes), ví dụ
  ``iterations=100|300,c=0.5|1.0`` sinh ra 3 x 2 = 6 cấu hình.

  Tham số theo bot (bỏ trống dùng mặc định):
    random          seed
    minimax         depth (2), max_candidates (20), radius (2)
    alphabeta       depth (2), max_candidates (20), radius (2)
    mcts            iterations (500), c (1.414), seed, root_policy (visits | mean)
    mcts_heuristic  iterations (500), c (0.65), seed, max_candidates (10),
                    rollout_depth (4), root_policy (visits | mean)

  Bot A là "subject": summary.csv tính thắng/hòa/thua theo góc nhìn bot A.
  Log vẫn ghi kết quả tuyệt đối theo phe X/O, không theo góc nhìn subject.

VÍ DỤ::

    python -m experiments.run_benchmarks --games 40 \\
        --match "mcts:iterations=100|300|500,c=0.5|1.0|1.4|2.0 vs random"
    python -m experiments.run_benchmarks --games 40 \\
        --match "minimax:depth=2|3 vs alphabeta:depth=2|3"
    python -m experiments.run_benchmarks --resume logs/experiments/run_<...>
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import os
import platform
import random
import re
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from experiments.log_schema import (GAME_CSV_FIELDS, MOVE_CSV_FIELDS,
                                    SCHEMA_VERSION, SUMMARY_CSV_FIELDS, AgentSpec,
                                    game_csv_row, make_game_record,
                                    make_move_record, move_csv_rows, read_jsonl,
                                    side_name, summary_rows, write_csv)
from src.agents import AlphaBetaAgent, MinimaxAgent, RandomAgent
from src.agents.mcts_agent import MCTSAgent
from src.agents.mcts_heuristic_agent import MCTSHeuristicAgent
from src.config import (BOARD_SIZE, DEFAULT_CANDIDATE_RADIUS, DEFAULT_MAX_CANDIDATES,
                        WIN_LENGTH, X)
from src.core.game_engine import GameEngine

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MATCH = "mcts:iterations=100|300|500,c=0.5|1.0|1.4|2.0 vs random"
OPPONENT_SEED_OFFSET = 10_000
MIN_RECOMMENDED_GAMES = 20
DEFAULT_OUT = ROOT / "logs" / "experiments"

# kind -> (tên lớp agent, impl, tên tham số của constructor)
AGENT_KINDS = {
    "random": ("RandomAgent", "uniform_legal", {"seed": "seed"}),
    "minimax": ("MinimaxAgent", "search",
                {"depth": "depth", "max_candidates": "max_candidates",
                 "radius": "candidate_radius"}),
    "alphabeta": ("AlphaBetaAgent", "search",
                  {"depth": "depth", "max_candidates": "max_candidates",
                   "radius": "candidate_radius"}),
    "mcts": ("MCTSAgent", "basic",
             {"iterations": "iterations", "c": "exploration", "seed": "seed",
              "root_policy": "root_policy"}),
    "mcts_heuristic": ("MCTSHeuristicAgent", "heuristic",
                       {"iterations": "iterations", "c": "exploration", "seed": "seed",
                        "max_candidates": "max_candidates",
                        "rollout_depth": "rollout_depth", "root_policy": "root_policy"}),
}
AGENT_PARAMS = {
    "random": {"seed": (int, None)},
    "minimax": {"depth": (int, 2), "max_candidates": (int, DEFAULT_MAX_CANDIDATES),
                "radius": (int, DEFAULT_CANDIDATE_RADIUS)},
    "alphabeta": {"depth": (int, 2), "max_candidates": (int, DEFAULT_MAX_CANDIDATES),
                  "radius": (int, DEFAULT_CANDIDATE_RADIUS)},
    "mcts": {"iterations": (int, 500), "c": (float, 1.414), "seed": (int, None),
             "root_policy": (str, "visits")},
    "mcts_heuristic": {"iterations": (int, 500), "c": (float, 0.65), "seed": (int, None),
                       "max_candidates": (int, 10), "rollout_depth": (int, 4),
                       "root_policy": (str, "visits")},
}
ALIASES = {"ab": "alphabeta", "alpha-beta": "alphabeta", "alpha_beta": "alphabeta",
           "mm": "minimax", "rand": "random", "uct": "mcts", "mcts-h": "mcts_heuristic",
           "mcts_h": "mcts_heuristic", "mctsh": "mcts_heuristic",
           "mcts-heuristic": "mcts_heuristic"}


# --------------------------------------------------------------------------- bot spec
def fmt_num(value: float) -> str:
    return f"{value:.4g}"


def label(spec: dict) -> str:
    kind = spec["kind"]
    if kind in ("mcts", "mcts_heuristic"):
        name = "MCTS" if kind == "mcts" else "MCTSH"
        text = f"{name}(it={spec['iterations']},c={fmt_num(spec['c'])}"
        if kind == "mcts_heuristic":
            text += f",k={spec['max_candidates']},rd={spec['rollout_depth']}"
        if spec["root_policy"] != "visits":
            text += f",root={spec['root_policy']}"
        return text + (f",seed={spec['seed']})" if "seed" in spec else ")")
    if kind in ("alphabeta", "minimax"):
        name = "AlphaBeta" if kind == "alphabeta" else "Minimax"
        return f"{name}(d={spec['depth']},k={spec['max_candidates']},r={spec['radius']})"
    return f"Random(seed={spec['seed']})" if "seed" in spec else "Random"


def parse_bot(text: str) -> list[dict]:
    """'mcts:iterations=100|300,c=0.5' -> danh sách spec đã mở rộng lưới."""
    name, _, rest = text.strip().partition(":")
    kind = ALIASES.get(name.strip().lower(), name.strip().lower())
    if kind not in AGENT_PARAMS:
        raise ValueError(f"bot không hợp lệ '{name}' (chọn: {', '.join(AGENT_PARAMS)})")
    params = AGENT_PARAMS[kind]
    given: dict[str, list] = {}
    for item in filter(None, (part.strip() for part in rest.split(","))):
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or key not in params:
            raise ValueError(f"tham số '{item}' không hợp lệ cho {kind} "
                             f"(có: {', '.join(params)})")
        cast = params[key][0]
        try:
            given[key] = [cast(value) for value in raw.split("|")]
        except ValueError:
            raise ValueError(f"giá trị '{raw}' của {key} phải là {cast.__name__}") from None

    axes = [(key, given.get(key, [default])) for key, (_, default) in params.items()
            if key in given or default is not None]
    specs = []
    for combo in itertools.product(*(values for _, values in axes)):
        spec = {"kind": kind, **{key: value for (key, _), value in zip(axes, combo)}}
        if kind in ("minimax", "alphabeta") and spec["depth"] < 1:
            raise ValueError("depth phải >= 1")
        if kind in ("mcts", "mcts_heuristic"):
            if spec["iterations"] < 1:
                raise ValueError("iterations phải >= 1")
            if spec["root_policy"] not in ("visits", "mean"):
                raise ValueError("root_policy phải là visits hoặc mean")
            if kind == "mcts" and spec["c"] <= 0:
                raise ValueError("c của mcts phải > 0")
            if kind == "mcts_heuristic" and (spec["c"] < 0 or spec["max_candidates"] < 1
                                             or spec["rollout_depth"] < 1):
                raise ValueError("c >= 0, max_candidates >= 1, rollout_depth >= 1")
        specs.append(spec)
    return specs


def build_configs(matches: list[str]) -> dict[str, dict]:
    configs: dict[str, dict] = {}
    for match in matches:
        parts = match.split(" vs ")
        if len(parts) != 2:
            raise ValueError(f"cặp đấu phải có dạng '<bot A> vs <bot B>': '{match}'")
        for a, b in itertools.product(parse_bot(parts[0]), parse_bot(parts[1])):
            configs.setdefault(f"{label(a)} vs {label(b)}",
                               {"subject": a, "opponent": b, "match": match})
    return configs


def agent_spec(spec: dict) -> AgentSpec:
    """Chuyển spec CLI sang mô tả agent trong log (tên lớp + impl + tham số)."""
    agent, impl, mapping = AGENT_KINDS[spec["kind"]]
    params = {mapping[key]: value for key, value in spec.items() if key in mapping}
    return AgentSpec(agent, impl, params)


def constructor_kwargs(spec: dict) -> dict:
    """Tham số khởi tạo agent thật, theo đúng tên tham số của constructor."""
    mapping = AGENT_KINDS[spec["kind"]][2]
    kwargs = {mapping[key]: value for key, value in spec.items() if key in mapping}
    kwargs.pop("seed", None)
    return kwargs


def build_agent(spec: dict, game_seed: int):
    kind = spec["kind"]
    seed = spec.get("seed", game_seed)
    kwargs = constructor_kwargs(spec)
    if kind == "random":
        return RandomAgent(seed=seed)
    if kind == "mcts":
        return MCTSAgent(seed=seed, **kwargs)
    if kind == "mcts_heuristic":
        return MCTSHeuristicAgent(seed=seed, **kwargs)
    cls = AlphaBetaAgent if kind == "alphabeta" else MinimaxAgent
    return cls(**kwargs)


# --------------------------------------------------------------------------- one game
def make_opening(seed: int, plies: int) -> list[tuple[int, int]]:
    """Khai cuộc ngẫu nhiên trong vùng giữa 5x5; cùng seed -> cùng khai cuộc."""
    if plies <= 0:
        return []
    low, high = max(0, BOARD_SIZE // 2 - 2), min(BOARD_SIZE - 1, BOARD_SIZE // 2 + 2)
    cells = [(r, c) for r in range(low, high + 1) for c in range(low, high + 1)]
    return random.Random(seed).sample(cells, plies)


def play_game(task: dict) -> dict:
    """Chơi một ván, trả về bản ghi v3 đã qua validator."""
    seed = task["seed"]
    subject_side = X if task["subject_side"] == "X" else -X
    opponent_side = -subject_side

    random.seed(seed)  # Minimax/AlphaBeta bẻ hòa bằng random toàn cục
    agents = {subject_side: build_agent(task["subject"], seed),
              opponent_side: build_agent(task["opponent"], seed + OPPONENT_SEED_OFFSET)}
    players = {side_name(subject_side): agent_spec(task["subject"]),
               side_name(opponent_side): agent_spec(task["opponent"])}

    engine = GameEngine()
    moves: list[dict] = []
    opening = make_opening(seed, task["opening_plies"])
    for move in opening:
        record = engine.play(move)
        moves.append(make_move_record(ply=len(engine.history), side=side_name(record.player),
                                      agent=None, move=record.move, source="opening"))

    started_at = datetime.now(timezone.utc).isoformat()
    started = time.perf_counter()
    while not engine.is_over:
        side = engine.current_player
        agent = agents[side]
        record = engine.step(agent)
        moves.append(make_move_record(
            ply=len(engine.history), side=side_name(side),
            agent=players[side_name(side)].agent, move=record.move,
            stats=agent.last_stats.to_dict()))
    wall = time.perf_counter() - started
    ended_at = datetime.now(timezone.utc).isoformat()

    winner = engine.winner
    result = {
        "winner_side": None if winner is None else side_name(winner),
        "winner_agent": None if winner is None else players[side_name(winner)].agent,
        "reason": "board_full" if winner is None else "five_in_a_row",
    }
    seeds = {"policy": "pair", "base": task["base_seed"], "pair": seed,
             side_name(subject_side): seed,
             side_name(opponent_side): seed + OPPONENT_SEED_OFFSET}
    return make_game_record(
        run_id=task["run_id"], game_id=task["game_id"], config_id=task["config_id"],
        board_size=BOARD_SIZE, win_length=WIN_LENGTH, players=players, moves=moves,
        result=result, first_side="X", game_index=task["game_index"],
        pair_index=task["pair_index"], opening=opening, seeds=seeds,
        started_at=started_at, ended_at=ended_at, duration_seconds=round(wall, 6),
        timing_source="perf_counter_wall",
        provenance={"generator": "experiments.run_benchmarks", "schema": SCHEMA_VERSION},
    )


# --------------------------------------------------------------------------- metadata
def machine_info() -> dict:
    cpu = platform.processor() or "unknown"
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as source:
            for line in source:
                if line.startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    commit = None
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                capture_output=True, text=True, timeout=10
                                ).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return {"python": platform.python_version(), "platform": platform.platform(),
            "cpu": cpu, "logical_cpus": os.cpu_count(), "git_commit": commit}


def portable_command(argv: list[str]) -> str:
    """Command line without local paths, so logs can be published.

    ``sys.argv[0]`` and option values such as ``--run-dir`` are absolute on most
    machines. Replace the script with its module name and every absolute path
    with its last component, keeping the invocation readable.
    """
    parts = list(argv)
    if parts:
        parts[0] = "python -m experiments." + Path(parts[0]).stem
    text = " ".join(parts)
    # Drive-letter paths (may contain spaces in the user profile name).
    text = re.sub(r"[A-Za-z]:[\\/][^\s]*?(?=\s--|\s[A-Za-z-]+=|$|\s[A-Za-z]+:)",
                  lambda m: m.group(0).replace("\\", "/").rsplit("/", 1)[-1], text)
    return text


def build_manifest(args, configs: dict, run_id: str, planned_games: int) -> dict:
    conditions = []
    for index, (config_id, config) in enumerate(configs.items()):
        conditions.append({
            "condition_index": index,
            "config_id": config_id,
            "games": args.games,
            "pairs": args.games // 2,
            "players": {"A": agent_spec(config["subject"]).to_dict(),
                        "B": agent_spec(config["opponent"]).to_dict()},
            "match": config["match"],
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "manifest",
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "board": {"size": BOARD_SIZE, "win_length": WIN_LENGTH},
        "coordinate_base": 0,
        "seed_policy": {
            "type": "pair", "base": args.seed, "pair_offset": 0,
            "opponent_offset": OPPONENT_SEED_OFFSET, "global_random_seed": "pair",
            "note": "cặp i dùng seed = base + i cho cả hai ván; bot A = seed cặp, "
                    "bot B = seed cặp + offset",
        },
        "opening_plies": args.opening_plies,
        "time_limit": "none: MCTS chặn bằng iterations, Minimax/Alpha-Beta bằng depth, "
                      "Random tức thời",
        "workers": args.workers,
        "conditions": conditions,
        "planned_games": planned_games,
        "completed_games": 0,
        "environment": machine_info(),
        "provenance": {"generator": "experiments.run_benchmarks",
                       "command": portable_command(sys.argv)},
    }


# --------------------------------------------------------------------------- CLI
def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--match", action="append", metavar='"A vs B"',
                        help=f'cặp đấu, viết nhiều lần được. Mặc định: "{DEFAULT_MATCH}"')
    parser.add_argument("--games", type=int, default=20,
                        help="số ván mỗi cấu hình, phải chẵn (khuyến nghị 40-100)")
    parser.add_argument("--seed", type=int, default=2024, help="seed gốc")
    parser.add_argument("--workers", type=int, default=1,
                        help="số tiến trình song song (1 để đo thời gian chính xác)")
    parser.add_argument("--opening-plies", type=int, default=0,
                        help="số nước khai cuộc ngẫu nhiên do script đặt trước (0..8)")
    parser.add_argument("--out", default=str(DEFAULT_OUT),
                        help="thư mục gốc chứa thư mục run")
    parser.add_argument("--run-dir", help="ghi thẳng vào thư mục run có sẵn")
    parser.add_argument("--resume", metavar="RUN_DIR",
                        help="chạy tiếp một thư mục run bị ngắt giữa chừng")
    args = parser.parse_args(argv)
    args.match = args.match or [DEFAULT_MATCH]

    if args.games < 2 or args.games % 2:
        parser.error("--games phải là số chẵn >= 2 (mỗi cặp gồm 2 ván hoán đổi bên)")
    if not 0 <= args.opening_plies <= 8:
        parser.error("--opening-plies phải nằm trong khoảng 0..8")
    if args.workers < 1:
        parser.error("--workers phải >= 1")
    try:
        args.configs = build_configs(args.match)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def load_completed(run_dir: Path) -> set[tuple[str, int]]:
    path = run_dir / "games.jsonl"
    done: set[tuple[str, int]] = set()
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # dòng cuối bị cắt do ngắt đột ngột: ván đó sẽ chạy lại
        done.add((record["config_id"], record["game_index"]))
    return done


def finalize(run_dir: Path, manifest: dict) -> dict[str, Path]:
    """Đọc lại JSONL (gồm cả ván của lần chạy trước), ghi manifest + CSV."""
    records = read_jsonl(run_dir / "games.jsonl")
    order = {condition["config_id"]: condition["condition_index"]
             for condition in manifest["conditions"]}
    records.sort(key=lambda record: (order.get(record["config_id"], 0), record["game_index"]))
    (run_dir / "games.jsonl").write_text(
        "".join(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                for record in records), encoding="utf-8")

    manifest["completed_games"] = len(records)
    (run_dir / "experiment.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8")
    write_csv(run_dir / "games.csv", [game_csv_row(r) for r in records], GAME_CSV_FIELDS)
    write_csv(run_dir / "moves.csv",
              [row for record in records for row in move_csv_rows(record)], MOVE_CSV_FIELDS)
    write_csv(run_dir / "summary.csv", summary_rows(records), SUMMARY_CSV_FIELDS)
    return {name: run_dir / name for name in
            ("experiment.json", "games.jsonl", "games.csv", "moves.csv", "summary.csv")}


def print_summary(path: Path) -> None:
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))
    if not rows:
        return
    width = max(len(row["config_id"]) for row in rows) + 2
    print(f"\n{'cấu hình':<{width}}{'bot':<24}{'W-D-L':<10}{'win%':>7}{'ms/nước':>10}")
    for row in rows:
        moves = row["avg_move_seconds"]
        print(f"{row['config_id']:<{width}}{row['agent']:<24}"
              f"{row['wins']}-{row['draws']}-{row['losses']:<6}"
              f"{float(row['win_rate']) * 100:>6.1f}%"
              f"{(f'{float(moves) * 1000:.1f}' if moves else '-'):>10}")
    params = {(row["agent"], row["params_json"]) for row in rows} - {(r["agent"], "{}") for r in rows}
    if params:
        print("\ntham số từng bot:")
        for agent, encoded in sorted(params):
            print(f"  {agent}: {encoded}")


def main(argv=None) -> None:
    args = parse_args(argv)
    configs = args.configs
    total_games = args.games * len(configs)

    if args.resume:
        run_dir = Path(args.resume)
        if not run_dir.is_dir():
            sys.exit(f"Không tìm thấy thư mục {run_dir}")
        if (run_dir / "experiment.json").exists() and not (run_dir / "games.jsonl").exists():
            sys.exit(f"{run_dir} đã hoàn tất, không cần --resume.")
    elif args.run_dir:
        run_dir = Path(args.run_dir)
    else:
        stamp = f"{datetime.now():%Y%m%dT%H%M%S}_seed{args.seed}"
        run_dir = Path(args.out) / f"run_{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    run_id = run_dir.name

    if args.games < MIN_RECOMMENDED_GAMES:
        print(f"CẢNH BÁO: {args.games} ván/cấu hình < mức khuyến nghị "
              f"{MIN_RECOMMENDED_GAMES} (chỉ nên dùng để chạy thử).", file=sys.stderr)

    done = load_completed(run_dir)
    tasks = []
    for config_index, (config_id, config) in enumerate(configs.items()):
        for game_index in range(args.games):
            if (config_id, game_index) in done:
                continue
            pair_index = game_index // 2
            tasks.append({
                "run_id": run_id, "config_id": config_id,
                "game_id": f"cfg{config_index:02d}_g{game_index:03d}",
                "subject": config["subject"], "opponent": config["opponent"],
                "game_index": game_index, "pair_index": pair_index,
                "subject_side": "X" if game_index % 2 == 0 else "O",
                "seed": args.seed + pair_index, "base_seed": args.seed,
                "opening_plies": args.opening_plies,
            })

    print(f"{len(configs)} cấu hình x {args.games} ván = {total_games} ván "
          f"({len(tasks)} cần chạy, workers={args.workers}) -> {run_dir}")

    games_path = run_dir / "games.jsonl"
    started = time.perf_counter()

    def accept(record: dict, index: int) -> None:
        output.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        output.flush()
        print(f"[{index}/{len(tasks)}] {record['config_id']} #{record['game_index']}: "
              f"{record['result']['winner_side'] or 'draw'} ({record['move_count']} nước)",
              flush=True)

    with games_path.open("a", encoding="utf-8") as output:
        try:
            if args.workers <= 1:
                for index, task in enumerate(tasks, 1):
                    accept(play_game(task), index)
            else:
                with ProcessPoolExecutor(max_workers=args.workers) as pool:
                    futures = [pool.submit(play_game, task) for task in tasks]
                    for index, future in enumerate(as_completed(futures), 1):
                        accept(future.result(), index)
        except KeyboardInterrupt:
            print(f"\nĐã dừng. Các ván xong đã lưu; chạy tiếp bằng: --resume {run_dir}")
            sys.exit(130)

    manifest = build_manifest(args, configs, run_id, total_games)
    finalize(run_dir, manifest)

    print(f"\nĐã ghi vào {run_dir}:\n  experiment.json\n  games.jsonl\n  "
          f"games.csv\n  moves.csv\n  summary.csv")
    print_summary(run_dir / "summary.csv")
    print(f"Tổng thời gian: {time.perf_counter() - started:.1f}s")


if __name__ == "__main__":
    main()
