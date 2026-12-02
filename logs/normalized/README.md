# Bộ log thực nghiệm Caro AI (schema v3)

Thư mục này chứa dữ liệu gốc của báo cáo: **1.988 ván** giữa các agent trong
`src/agents/`. Mỗi run là một thư mục tự mô tả, đọc được độc lập.

## Cấu trúc một run

```
<run_id>/
  experiment.json   manifest: bot, tham số, điều kiện, seed, môi trường
  games.jsonl       nguồn dữ liệu chính — một ván một dòng
  games.csv         dẫn xuất: một dòng một ván
  moves.csv         dẫn xuất: một dòng một nước
  summary.csv       dẫn xuất: một dòng mỗi (cấu hình, bot)
```

`games.jsonl` là nguồn duy nhất; ba file CSV sinh lại được từ nó. Thứ tự ưu
tiên khi có khác biệt: JSONL thắng.

## Quy ước

- `result.winner_side` là `"X"`, `"O"` hoặc `null` (hòa) — luôn tuyệt đối theo
  phe, không theo góc nhìn subject. Hòa có `reason: "board_full"`.
- `move` là `[row, col]`, gốc 0. Mỗi nước có `side`, `agent`, `source`
  (`agent` hoặc `opening`) và `stats` (9 trường `SearchStats`).
- Thiếu dữ liệu ghi `null`, không suy diễn.
- `players.X` / `players.O` cho biết agent, biến thể (`impl`) và tham số.

## Danh mục run

| Run | Ván | Cặp đấu | Nguồn gốc |
|---|---:|---|---|
| `RandvsMCTS` | 480 | MCTS (i×c) vs Random | benchmark bundle |
| `RandvsMCTS-H` | 480 | MCTS-Heuristic (i×c) vs Random | benchmark bundle |
| `mcts_vs_alpha_beta_...082729...-mcts_heuristic` | 480 | MCTS-Heuristic vs Alpha-Beta d=2 | JSONL v1 |
| `mcts_vs_alpha_beta_...092536...-mcts_basic` | 480 | MCTS basic vs Alpha-Beta d=2 | JSONL v2 |
| `minimax_alphabeta_full_...` | 40 | Minimax vs Alpha-Beta, d=2 và d=3 | legacy folder |
| `random_alphabeta_full_...` | 20 | Random vs Alpha-Beta d=2 | legacy folder |
| `logs-web_saves` | 8 | ván rời lưu từ Web UI | web save |

Tổng: 1.988 ván / 7 run.

> **Lưu ý về hai run MCTS vs Alpha-Beta.** Run `082729` được ghi bởi mã cũ
> nhưng thực chất chạy **MCTS heuristic** (có `max_candidates`/`rollout_depth`
> trong cấu hình, số nước trung bình 63). Run `092536` chạy **MCTS basic**
> (rollout ngẫu nhiên đến hết ván, 10,8 nước trung bình). Hai biến thể cho kết
> quả trái ngược nên **không được gộp**; trường `players.*.impl` và hậu tố tên
> run phân biệt chúng.

## Đọc dữ liệu

```python
import json
from pathlib import Path

for line in Path("logs/normalized/RandvsMCTS/games.jsonl").open(encoding="utf-8"):
    game = json.loads(line)
    print(game["config_id"], game["result"]["winner_side"], game["move_count"])
```

Bảng tỷ lệ thắng gọn nhất là `summary.csv` (mở trực tiếp bằng Excel):

```python
import csv
rows = list(csv.DictReader(open(
    "logs/normalized/RandvsMCTS/summary.csv", encoding="utf-8-sig")))
for row in rows:
    print(row["config_id"], row["agent"], row["win_rate"])
```

CSV dùng `utf-8-sig` để Excel nhận đúng tiếng Việt; JSON/JSONL dùng `utf-8`
không BOM.

## Kiểm tra tính toàn vẹn

Mỗi ván đã được dựng lại trên bàn cờ thật trước khi đưa vào bộ dữ liệu này.
Có thể kiểm tra độc lập bằng đoạn mã sau (chỉ dùng thư viện chuẩn):

```python
import json
from pathlib import Path

SIZE, WIN = 9, 5
DIRS = ((0, 1), (1, 0), (1, 1), (1, -1))


def winner(grid):
    for r in range(SIZE):
        for c in range(SIZE):
            p = grid[r][c]
            if p == 0:
                continue
            for dr, dc in DIRS:
                n = 0
                while (0 <= r + n * dr < SIZE and 0 <= c + n * dc < SIZE
                       and grid[r + n * dr][c + n * dc] == p):
                    n += 1
                if n >= WIN:
                    return "X" if p == 1 else "O"
    return None


def check(game):
    assert game["move_count"] == len(game["moves"])
    grid = [[0] * SIZE for _ in range(SIZE)]
    for i, move in enumerate(game["moves"], 1):
        assert move["ply"] == i
        r, c = move["move"]
        assert grid[r][c] == 0, f"nước trùng ô: {move['move']}"
        grid[r][c] = 1 if move["side"] == "X" else -1
    assert winner(grid) == game["result"]["winner_side"]


run = Path("logs/normalized/RandvsMCTS")
for line in (run / "games.jsonl").open(encoding="utf-8"):
    check(json.loads(line))
print("ok")
```

Validator gốc còn kiểm tra thêm: `side` xen kẽ đúng thứ tự, `final_board` khớp
bàn cờ dựng lại, hòa chỉ khi bàn đầy, và `stats` đủ 9 trường.

## Nguồn gốc dữ liệu

Bộ dữ liệu này được chuẩn hóa từ các log thô do nhiều phiên bản mã khác nhau
sinh ra (JSONL, thư mục một-ván-một-file, và bundle `results.json`). Các log thô
không được đưa vào repo vì dung lượng và vì chứa đường dẫn máy cá nhân.

Mỗi `experiment.json` ghi lại `provenance.source_format` để biết bản ghi gốc
thuộc định dạng nào, và đường dẫn tuyệt đối đã được lược bỏ.

## Ghi chú môi trường

Log được tạo trên nhiều máy và hệ điều hành, nên **thời gian suy luận giữa các
run không so sánh trực tiếp được**. So sánh thời gian chỉ có nghĩa trong cùng
một run (cùng manifest `environment`). Các run legacy chạy Python 3.11.9 trên
Linux/WSL2 và Windows 10; tên CPU và OS được giữ nguyên trong manifest để truy
nguồn, nhưng đường dẫn tuyệt đối của máy cá nhân đã được lược bỏ.

