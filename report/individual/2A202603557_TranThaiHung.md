# Báo cáo Day 26 · Track 3 · Trần Thái Hưng · 2A202603557

Fork: https://github.com/ghism137/K5-L3A-Track3-Day24-TranThaiHung-2A202603557-MCP-A2A-AI-Gateway
Commit cuối: <điền mã commit>

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

Ghi chú trung thực: dòng `fault=0` đã được đo một lần (`results/runs.csv`, `2026-12-10T05:54:00Z`,
`workflow_sha=aed983b583ae`) **trước** khi viết mục này, nên dòng đó là số đã biết, không phải dự
đoán. Hai dòng `fault=0.05` và `fault=0.2` là dự đoán thật, commit trước lần chạy đầu tiên của chúng.

**Cơ sở tính** (đọc từ code, không chạy thử):

- Server (`src/evidence_mock/server.py`) cho **mỗi lời gọi** một xác suất `f` trả lỗi
  `503 service unavailable, try again`, độc lập giữa các lời gọi, RNG không cố định seed.
- `classify()` xếp lỗi này là `TRANSIENT` (khớp `503`, `unavailable`, `try again`), nên
  `ResilientGateway` retry; `RetryPolicy.max_attempts = 3` → một request chỉ hỏng hẳn khi cả 3 lần
  đều lỗi, xác suất `f³`.
- Với N request logic: kỳ vọng `retries ≈ N·(f + f²)` (lần lỗi thứ 1 và 2 được retry, lần thứ 3
  thì không), `server_calls ≈ N·(1 + f + f²)`, `failures ≈ N·f³`.
- `fault=0` cho N = 470 request (mỗi case gọi mỗi tool đúng 1 lần, nên không có cache hit). Luồng
  gọi tool phụ thuộc trạng thái đơn và loại lời khai, không phụ thuộc lỗi, nên N giữ khoảng 470;
  chỉ giảm vài request nếu `get_order` của một case hỏng hẳn (case đó dừng sớm).
- **Điểm khác với giả định của đề:** `solve_case` gọi mọi tool bằng `gateway.try_call(...)`, không
  dùng `gateway.call(...)`. Request hỏng hẳn **không raise `GatewayError` ra CLI**, nên CLI không ghi
  fallback; thay vào đó verifier gặp `SOURCE_UNAVAILABLE` và **hạ cấp** case
  (`needs_investigation`, confidence ≤ 0,3, `ESCALATE_TO_MANUAL_REVIEW`). Vì vậy tôi dự đoán
  `fallback_cases = 0` ở mọi mức lỗi, còn lỗi thật sẽ hiện ở cột `failures` và ở số case verifier
  ghi `DOWNGRADED_SOURCE_UNAVAILABLE` trong trace.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 (đã đo) | 0 (đã đo) | Không tiêm lỗi → không lần gọi nào lỗi, không retry; 470 `requests` = 470 `server_calls` |
| `fault=0.05` | ≈ 25 (khoảng 15–35) | 0 | 470 × (0,05 + 0,0025) ≈ 24,7. Xác suất một request hỏng cả 3 lần là 0,05³ = 0,000125, kỳ vọng 470 × 0,000125 ≈ 0,06 request → gần như chắc chắn 0 failure (xác suất có ít nhất 1 failure ≈ 6 %) |
| `fault=0.2` | ≈ 113 (khoảng 90–135) | 0 | 470 × (0,2 + 0,04) ≈ 113. Request hỏng hẳn: 470 × 0,008 ≈ 3,8 → kỳ vọng khoảng 4 failure; nhưng do `try_call`, các failure này thành case bị verifier hạ cấp, không thành fallback của CLI |

Dự đoán phụ (cùng cơ chế, để đối chiếu sau khi chạy):

| Điều kiện | `server_calls` | `failures` | Case bị verifier hạ cấp | Kết luận nghiệp vụ |
|---|---|---|---|---|
| `fault=0.05` | ≈ 495 (≈ 470 × 1,0525) | 0 | 0 | giống hệt `fault=0` |
| `fault=0.2` | ≈ 580 (≈ 470 × 1,24) | ≈ 4 (khoảng 1–7) | ≈ 4, mỗi failure rơi vào một case khác nhau | các case bị hạ cấp đổi thành `needs_investigation`; nếu failure trúng `get_order` thì case thành `insufficient_evidence` |

- `server_calls > requests` khi có lỗi vì **mỗi lần retry là một lời gọi thật tới server** nhưng
  vẫn chỉ là **một request logic**; idempotency không làm giảm số này vì lần gọi lỗi chưa có kết quả
  để cache.
- Thời gian chạy tăng do backoff (0,5 s sau lần lỗi 1, 1 s sau lần lỗi 2, có jitter): ở `fault=0.2`
  thêm khoảng 470 × (0,2 × 0,5 + 0,04 × 1) ≈ 66 s nếu tuần tự, ít hơn một chút vì payment, refund
  và shipment agent chạy song song. LLM không bị tiêm lỗi (chỉ MCP bị), nên phần phân loại lời khai
  không đổi.

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day26 simulate`)

<điền bảng kết quả `day26 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
