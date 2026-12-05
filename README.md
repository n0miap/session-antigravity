# Session Pulse (Google Antigravity UI Plugin)

**Session Pulse** là plugin giao diện gắn ở khung bên phải (side panel) của **Google Antigravity**, chuyên theo dõi **sức khỏe phiên hội thoại đang mở** theo thời gian thực — không tính tiền API/USD, không thư viện ngoài, không quét nền toàn bộ lịch sử.

## Tính năng chính

- **Điểm Sức khỏe Phiên (0–100) & Bàn giao 1 chạm**: Đánh giá dựa trên độ phình ngữ cảnh (so với mốc `150K`, `/compact` `200K` và trần auto-compact `500K`), tỷ lệ cache hit gần đây, độ trễ phản hồi, media nạp lúc ngữ cảnh cao và tần suất lỗi → gợi ý *Mới bắt đầu / Khỏe · Tiếp tục / Nên /compact / Nên tạo phiên mới*, kèm nút **Copy `/compact`** & **Copy prompt bàn giao phiên mới**.
- **Đếm ngược giữ ấm Cache (Cache-Warm Timer)**: Theo dõi TTL giữ cache theo thời gian thực cho **Gemini 4 Hydrogen** (5 phút) và **Gemini 4 Neon** (59 phút).
- **Thước đo Đốt Quota & So sánh Model**: Tính `burn_tokens = uncached_input + 4 × output_tokens` (tách biệt với `cache_read`), so sánh trực tiếp tỷ lệ cache hit, số lần sập cache, độ trễ TB/max và tỷ trọng burn giữa các model trong cùng phiên.
- **Radar Hiệu năng & Phát hiện Thao tác thừa**:
  - Độ trễ trung bình & bước chậm nhất (bấm vào ô chậm nhất để nhảy thẳng tới bước đó).
  - Số lần **Sập Cache** kèm nguyên nhân (`model_switch`, `media`, `ttl_or_invalidate`).
  - Số lần **Đổi Model/Effort** giữa phiên.
  - Bắt **đọc lặp cùng vùng file** (`redundant_reads`), **Media/PDF nạp lúc ngữ cảnh `≥ 150K`**, và **sửa file trượt Target** (`edit_retry`).
- **2 Biểu đồ tương tác & Xuất CSV**: Biểu đồ *Ngữ cảnh theo Bước* và *Đốt Quota & Độ trễ*, hover xem chi tiết, click cột để nhảy thẳng tới bước đó.
- **Project Guardrails tùy biến (`guardrails.local.json`)**: Khai báo các rule kiểm tra đồng bộ đa repo (ví dụ firmware ↔ web contract, version bump `sw.js`, trạng thái build `pio run`) hoàn toàn tách khỏi mã nguồn để an toàn khi chia sẻ lên GitHub.

## Cài đặt & Phát triển (Windows)

Yêu cầu **Google Antigravity** và **Python 3** (`python`, `py`, hoặc `python3`) trong `PATH`.

1. Clone repo vào thư mục phát triển của bạn.
2. (Tuỳ chọn) Copy `guardrails.example.json` thành `guardrails.local.json` và chỉnh rule cho các project của riêng bạn (file `guardrails.local.json` đã được `.gitignore` bỏ qua).
3. Cài đặt vào thư mục plugin của Antigravity bằng PowerShell:

```powershell
# Tạo NTFS Junction (nếu Antigravity chưa khóa thư mục plugin):
powershell -ExecutionPolicy Bypass -File .\scripts\link-plugin.ps1

# Hoặc đồng bộ copy trực tiếp (an toàn kể cả khi Antigravity đang mở):
powershell -ExecutionPolicy Bypass -File .\scripts\sync-plugin.ps1
```

Sau đó khởi động lại Antigravity (hoặc bật **Session Pulse** trong **Customizations → Installed**) rồi bấm `+` ở khung bên phải để mở **Session Pulse**.

## Cấu trúc thư mục

```text
session-pulse/
├── plugin.json                    # Manifest plugin Antigravity
├── guardrails.example.json        # Mẫu cấu hình guardrails (git-tracked)
├── guardrails.local.json          # Cấu hình cá nhân (gitignored, tuỳ chọn)
├── assets/logo.svg                # Biểu tượng plugin
├── scripts/link-plugin.ps1        # Tạo NTFS Junction vào ~/.gemini/config/plugins/
├── sidecars/pulse/
│   ├── sidecar.json               # Đăng ký SIDECAR_UI_ENTRYPOINT_AUX_PANE
│   ├── package.json               # Khai báo ES Module
│   ├── main.mjs                   # Node sidecar cache theo mtime:size
│   ├── session_analyzer.py        # Bộ phân tích transcript.jsonl thuần Python stdlib
│   └── index.html                 # Giao diện side panel tự chứa
└── tests/
    └── test_session_analyzer.py   # Bộ kiểm thử unittest
```

## Chạy kiểm thử

```bash
python -m unittest discover -s tests -v
```

## Giấy phép

[MIT](LICENSE)
