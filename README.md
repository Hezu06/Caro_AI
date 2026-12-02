# Caro AI 9×9

Caro AI là bài tập lớn môn Trí tuệ Nhân tạo về tìm kiếm nước đi trên bàn cờ 9×9. Dự án cài đặt MiniMax, MiniMax kết hợp cắt tỉa Alpha-Beta và Monte Carlo Tree Search (MCTS) với UCT. Giao diện Sketchbook cho phép chơi với máy hoặc cho hai thuật toán đấu với nhau trên cùng một bàn cờ.

Một bên thắng khi có ít nhất năm quân liên tiếp theo hàng ngang, hàng dọc hoặc đường chéo. Dự án không áp dụng luật cấm nước đi hay luật chặn hai đầu. Bàn cờ đầy mà không có bên thắng thì ván đấu hòa.

## Chạy demo

Cài [uv](https://docs.astral.sh/uv/getting-started/installation/) trước khi chạy. Repository ghim Python 3.11 trong `.python-version` và dùng `uv.lock` để cố định các phiên bản phụ thuộc.

```sh
git clone https://github.com/Hezu06/Caro_AI.git
cd Caro_AI
uv run --locked python main.py
```

Nếu đã tải mã nguồn, chỉ cần chạy lệnh cuối từ thư mục chứa `main.py`. Mở URL localhost in trong terminal nếu trình duyệt không tự mở. Cổng mặc định là `8080`; nếu cổng này đang bận, hãy dùng URL chương trình in ra. Nhấn `Ctrl+C` để dừng.

Muốn mở giao diện desktop thay cho Sketchbook, chạy `uv run --locked python main.py --customtkinter`. Cách này cần môi trường có hỗ trợ cửa sổ đồ họa.

## Thử các thuật toán trên Web

- **Human vs AI:** chọn **MCTS**, chơi X và đánh một nước để quan sát máy đáp lại. Trong **Match Settings**, có thể chỉnh hệ số khám phá `C`, số vòng lặp `I` và tiêu chí chọn nước cuối: số lượt thăm lớn nhất `N` hoặc phần thưởng trung bình lớn nhất `W/N`. Bấm **Apply MCTS settings** sau khi chỉnh.
- **AI vs AI:** chọn thuật toán riêng cho X và O. Để quan sát tác dụng của cắt tỉa, có thể đặt MiniMax và Alpha-Beta ở cùng độ sâu, chẳng hạn `d = 2`, rồi xem số nút đã duyệt và thời gian suy luận. Một ván demo không thay thế cho phép đo trên cùng tập thế cờ.
- **Nhật ký:** Web UI gửi ván hoàn tất về máy chủ để lưu tệp JSON trong `logs/`. Nhật ký ghi nhận cấu hình, các nước đi và kết quả ván.

[**MCTS-H**](src/agents/mcts_heuristic_agent.py) là một agent riêng trong mã nguồn. Lựa chọn **MCTS** trên Web chạy MCTS cơ bản; giao diện này hiện chưa có lựa chọn MCTS-H.

## Cấu trúc mã nguồn

| Thư mục | Nội dung |
| --- | --- |
| [`src/core/`](src/core/) | Bàn cờ, luật chơi và điều phối lượt đi. |
| [`src/agents/`](src/agents/) | MiniMax, Alpha-Beta, MCTS, MCTS-H và các agent khác. |
| [`src/evaluation/`](src/evaluation/) | Hàm đánh giá thế cờ. |
| [`src/ui/`](src/ui/) | Giao diện Sketchbook, máy chủ Web và giao diện CustomTkinter. |
| [`docs/`](docs/) | Ghi chú kỹ thuật và kết quả so sánh MiniMax/Alpha-Beta từ phiên bản trước. |

