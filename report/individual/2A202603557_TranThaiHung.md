# Báo cáo Day 26 · Track 3 · Trần Thái Hưng · 2A202603557

Fork: https://github.com/ghism137/K5-L3A-Track3-Day24-TranThaiHung-2A202603557-MCP-A2A-AI-Gateway
Commit cuối: commit nộp bài cuối cùng trên nhánh `main` (code chạy lần cuối: `08ed978`,
`workflow_sha=aed983b583ae`)

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `ffc34f8` (2026-12-10T06:01:51Z), trước lần chạy `fault=0.05` đầu tiên (kết thúc
lúc 06:05:41Z, chạy khoảng 173 s nên bắt đầu khoảng 06:02:48Z).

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

| Chỉ số | Dự đoán `fault=0.05` | Đo `fault=0.05` | Dự đoán `fault=0.2` | Đo `fault=0.2` |
|---|---|---|---|---|
| `requests` | ≈ 470 | 470 | ≈ 470, giảm nếu `get_order` hỏng | 464 |
| `retries` | ≈ 25 (15–35) | 27 | ≈ 113 (90–135) | 108 |
| `server_calls` | ≈ 495 | 497 | ≈ 580 | 572 |
| `failures` | 0 | 0 | ≈ 4 (1–7) | 4 |
| `fallback_cases` | 0 | 0 | 0 | 0 |
| case verifier hạ cấp | 0 | 0 | ≈ 4 | 4 |

Không dự đoán nào nằm ngoài khoảng đã nêu. Hai chỗ lệch nhỏ, đều giải thích được bằng cơ chế:

- `retries` ở `fault=0.2` thấp hơn kỳ vọng 5 lần (108 so với 113): lỗi tiêm theo RNG không cố định
  seed nên dao động quanh kỳ vọng; với 464 request, độ lệch chuẩn của số lần retry khoảng
  √(464 × 0,24) ≈ 10, nên 108 nằm trong khoảng một độ lệch chuẩn.
- `requests` giảm 6 (470 → 464) đúng cơ chế đã nêu ở mục 0: ở case `L3A_MOCK_066`, `get_order`
  hỏng cả 3 lần nên order-agent dừng sớm, các agent payment, refund và policy không được giao việc.
- Dự đoán quan trọng nhất là `fallback_cases = 0` ở cả hai mức lỗi, **khác với giả định của đề**
  ("ở `fault=0.2` sẽ có fallback"). Dự đoán này đúng vì `solve_case` dùng `try_call`: lỗi cạn retry
  không raise ra CLI mà thành 4 case bị verifier hạ cấp. Lỗi vẫn quan sát được ở cột `failures` (4)
  và trong trace (`DOWNGRADED_SOURCE_UNAVAILABLE`).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`). Cả 4 lần chạy cùng `workflow_sha` nên cùng một code.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `aed983b583ae` | 470 | 470 | 0 | 0 | 0 |
| `fault=0.05` | `aed983b583ae` | 470 | 497 | 27 | 0 | 0 |
| `fault=0.2` | `aed983b583ae` | 464 | 572 | 108 | 4 | 0 |
| `final` (fault 0, bản được chấm) | `aed983b583ae` | 470 | 470 | 0 | 0 | 0 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Ở `fault=0.05`, retry che **toàn bộ**: 27 lời gọi
  lỗi, cả 27 được retry thành công, `failures = 0`, verifier PASS 100/100 case, kết luận nghiệp vụ
  giống hệt `fault=0` (64 `action_required`, 27 `no_action`, 9 `needs_investigation`). Ở
  `fault=0.2`, server trả 108 + 4 = 112 lời gọi lỗi (108 được retry, 4 là lần thử thứ 3 không
  được retry). 4 request hỏng hẳn chiếm 4 × 3 = 12 lời gọi lỗi; 100 lời gọi lỗi còn lại thuộc các
  request mà retry đã cứu được. Còn **4 request hỏng hẳn** trên 464 (0,86 %, kỳ vọng lý thuyết
  0,2³ = 0,8 %), làm 4 case bị hạ cấp. Như vậy với 3 lần thử, retry che
  được hoàn toàn ở `fault=0.05` và bắt đầu để lọt lỗi ở `fault=0.2`.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi lần retry là
  một lời gọi thật tới server nhưng vẫn thuộc **một request logic**, nên
  `server_calls = requests + retries`: `fault=0.05`: 470 + 27 = 497 (lớn hơn 5,7 %); `fault=0.2`:
  464 + 108 = 572 (lớn hơn 23,3 %). Idempotency không làm giảm số này vì lần gọi lỗi không có kết
  quả để cache; `cache_hits = 0` ở mọi lần chạy vì mỗi case gọi mỗi tool đúng một lần.
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** Không case
  nào bị fallback của CLI (`fallback_cases = 0`). 4 case bị verifier hạ cấp:

  | Case | Tool hỏng hẳn (3/3 lần) | Kết luận ở `fault=0.2` | Kết luận ở `final` |
  |---|---|---|---|
  | `L3A_MOCK_016` | `get_payments` | `insufficient_evidence`, `needs_investigation`, 0,3, hoàn 0 | `payment_mismatch`, hoàn tiền chênh lệch |
  | `L3A_MOCK_064` | `get_payments` | `insufficient_evidence`, `needs_investigation`, 0,3, hoàn 0 | `duplicate_charge` |
  | `L3A_MOCK_021` | `get_policy(data_sources)` | giữ `late_delivery_logistics`, hoàn 14,10 BRL, nhưng `needs_investigation`, 0,3 | `late_delivery_logistics`, `action_required`, 0,85 |
  | `L3A_MOCK_066` | `get_order` | `insufficient_evidence`, không trích được ref nào (`NO_EVIDENCE_CITED`) | `refund_pending` |

  Không case nào bị kết luận sai bằng dữ liệu đoán: thiếu nguồn thì hệ thống nói "không đủ
  evidence" và chuyển người xem lại. Cái giá là ở `fault=0.2` có 4 case mất kết luận đúng; vì vậy
  bản nộp được chạy lại ở fault 0 (`final`).
- Thời gian chạy (bật LLM): `fault=0` 177 s, `fault=0.05` 173 s, `fault=0.2` 238 s. Ở `fault=0.2`
  chậm thêm khoảng 61 s, khớp ước tính backoff ≈ 66 s ở mục 0; ở `fault=0.05` 27 lần retry không
  làm chậm thấy được vì thời gian LLM (khoảng 1,7 s mỗi case) chiếm phần lớn.

## 2. Naive so với resilient (`day26 simulate`)

| Kịch bản | Naive | Lời gọi (naive) | Resilient | Lời gọi | Retry | Gộp trùng | LLM |
|---|---|---|---|---|---|---|---|
| `happy_path` | OK | 4 | OK | 4 | 0 | 0 | |
| `transient_timeout` | **CRASH** (`TimeoutError`) | 2 | OK | 3 | 1 | 0 | |
| `server_503_twice` | **CRASH** (`503 service unavailable`) | 1 | OK | 4 | 2 | 0 | |
| `hung_call` | OK | 2 | OK | 3 | 1 | 0 | |
| `full_outage` | **CRASH** | 2 | FALLBACK → `insufficient_evidence` | 4 | 2 | 0 | |
| `not_found` | **CRASH** | 1 | FALLBACK → `insufficient_evidence` | 1 | 0 | 0 | |
| `bad_response` | **CRASH** | 2 | FALLBACK → `insufficient_evidence` | 2 | 0 | 0 | |
| `duplicate_calls` | OK | 5 | OK | 2 | 0 | 3 | |
| `llm_primary_down` | **CRASH** (`LLMError: overloaded`) | 1 | OK | 1 | 0 | 0 | secondary |
| `llm_bad_json` | **CRASH** (`no JSON object`) | 1 | OK | 1 | 0 | 0 | secondary |
| `llm_all_down` | **CRASH** | 1 | FALLBACK về luật | 1 | 0 | 0 | rule_fallback |

Naive crash ở 8/11 kịch bản; resilient không crash kịch bản nào (8 OK, 3 FALLBACK có kiểm soát).

**Kịch bản `server_503_twice`.** Naive gọi `get_order` một lần, server trả
`503 service unavailable` và naive raise `RuntimeError` ngay ở lời gọi đầu tiên: cả case mất.
Resilient sửa bằng hai cơ chế trong `resilience.py`: `classify()` thấy chuỗi `503` /
`unavailable` nên xếp lỗi vào `ErrorKind.TRANSIENT`; `_call_with_retry()` với
`RetryPolicy(max_attempts=3)` chờ backoff mũ có jitter (0,5 s, rồi 1 s) và thử lại, lần thứ 3 thành
công: 4 lời gọi, 2 retry, case OK. Đây cũng là cơ chế đã che 27 lỗi ở `fault=0.05`.

**Kịch bản `duplicate_calls`.** Naive gửi cả 5 lời gọi giống nhau tới server; resilient chỉ gửi 2,
gộp 3 lời gọi trùng nhờ `idempotency_key(case_id, tool, args)`: lời gọi trùng nhận lại kết quả đã
cache hoặc chờ chung lời gọi đang chạy (`_inflight`), không gọi server lần nữa.

## 3. Phân tích 3 case

Số liệu lấy từ `outputs/` và `traces/trace.jsonl` của lần chạy `final`.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Lời khách:** "I paid for order 17730abf… and never heard back. What happened?" Không nêu vấn đề
  cụ thể; LLM và bộ luật cùng phân loại `GENERAL_INQUIRY`.
- **Agent và tool:** coordinator giao `READ_COMPLAINT` cho intake-agent và `LOOKUP_ORDER` cho
  order-agent. order-agent gọi `get_order` →
  `ev_MOCK_EHIF0tQya_0pMJAm21swyJ3PhXR7KBLS`, `data.found = false`, kèm cảnh báo "entity not found
  in source system". order-agent handoff `ORDER_NOT_FOUND`; coordinator **dừng, không giao** payment,
  refund, shipment, policy (không có đơn thì không có gì để kiểm).
- **Kết luận:** `insufficient_evidence`, `needs_investigation`, confidence 0,3, hoàn 0 BRL,
  `responsible_parties = unknown`, hành động `ESCALATE_TO_MANUAL_REVIEW`, verifier PASS.
- **Vì sao không phải `unsupported_claim`:** `unsupported_claim` cần **có** evidence nói ngược lời
  khách (ví dụ đơn giao đúng hạn). Ở đây không có evidence nào về đơn; chỉ có evidence của **sự vắng
  mặt**. Ref `found=false` được trích dẫn chính là căn cứ cho kết luận "không đủ evidence", và
  confidence thấp vì hệ thống không biết vấn đề thật là gì.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_022`

- **Lời khách:** "Order e6b23db7… arrived 11 days late. I want compensation." Phân loại
  `LATE_DELIVERY` (LLM và luật khớp), khách nêu 11 ngày.
- **Agent, tool, ref:**

  | Agent | Tool | `evidence_ref` | Dùng để làm gì |
  |---|---|---|---|
  | order-agent | `get_order` | `ev_MOCK_DE0VbXVjK4Dw44hCAynvpxzR0p5DOOlV` | ngày hẹn 2017-05-12; order ghi giao 2017-05-17 |
  | order-agent | `get_order_items` | `ev_MOCK_D8ohRxLUNjY_yAv51yrcL44lhdphLraQ` | 2 item, `shipping_limit_date` 2017-04-26 21:01, phí ship 19,21 + 13,44 |
  | payment-agent | `get_payments` | `ev_MOCK_5WWaJKie6YdlnpEhluHDi1fMglu6Mziv` | 1 lần capture, khớp; không trích dẫn vì không hỗ trợ kết luận trễ |
  | shipment-agent | `get_shipment` | `ev_MOCK_MtyJ9jB5Rgdu6Sl2gvvypWK3LQFE8Tw7` | hãng Jadlog ghi giao 2017-05-18; bàn giao cho hãng 2017-05-04 |
  | policy-agent | `get_policy(data_sources)` | `ev_MOCK_mm2zpTLpjxmNrZy7_gV6UJgqem-aFKPS` | "Carrier tracking (shipment) is authoritative over the order record" |
  | policy-agent | `get_policy(late_delivery)` | `ev_MOCK_sJK2YmtIHVsEWdKfcuXSTTy2NWtP785q` | định nghĩa trễ, bồi thường = tổng phí ship, quy tắc trách nhiệm |

- **Xung đột:** order ghi giao 2017-05-17, shipment ghi 2017-05-18 (khác ngày lịch). shipment-agent
  handoff `DELIVERED_LATE` với `conflicts = 1`; coordinator hỏi policy `data_sources` trước khi dùng
  ngày giao, policy chọn carrier tracking → `data_conflicts = [{field: delivered_at, sources:
  [order.order_delivered_customer_date, shipment.delivered_at], selected_source:
  shipment.delivered_at, resolution_code: CARRIER_TRACKING_AUTHORITATIVE}]`.
- **Suy luận:** theo shipment, giao 2017-05-18 so với hẹn 2017-05-12 → trễ **6 ngày lịch** (theo
  order là 5 ngày; cả hai nguồn đều kết luận trễ, xung đột chỉ đổi số ngày). Bàn giao cho hãng
  2017-05-04, **sau** `shipping_limit_date` muộn nhất 2017-04-26 → lỗi seller.
- **Kết luận:** `late_delivery_seller`, `action_required`, confidence **0,85** (0,9 trừ đi vì có
  xung đột nguồn), hoàn 19,21 + 13,44 = **32,65 BRL** phí ship (một dòng
  `LATE_DELIVERY_FREIGHT_REFUND`, `entity_id` = order), trách nhiệm 2 seller của 2 item, hành động
  `REFUND_FREIGHT`, `NOTIFY_SELLER_SLA_BREACH`. `claim_assessments` = `partially_supported`: khách
  nói trễ 11 ngày, evidence chỉ chứng minh 6 ngày. Verifier PASS, 5 ref.

### 3.3 Một case không chắc: `L3A_MOCK_004` (`refund_pending`)

- **Lời khách:** "My order cdcdab9c… was canceled and I still haven't received my refund."
  Nhận khiếu nại lúc 2017-09-24 20:50.
- **Evidence:** `get_order` (`ev_MOCK_tbTiChQctJ81xSJQqze3AIf-rTlFk5pA`): đơn `canceled`.
  `get_payments`: 1 lần capture 276,48 BRL. `get_refunds`
  (`ev_MOCK_DnBMS-2cau4fYAdUcGIx0HGmREvLagfQ`): refund 276,48 BRL, yêu cầu 2017-09-17, trạng thái
  `pending`. `get_policy(refund_sla)` (`ev_MOCK_kPwbWgKOUi40pg1orkmQkng9ncN2U_YX`):
  `processing_days = 15`, "No new refund; inform the customer of the expected date".
- **Kết luận của hệ thống:** hạn = 2017-09-17 + 15 ngày = 2017-10-02; khiếu nại ngày 2017-09-24
  còn trong hạn → `refund_pending`, `no_action`, confidence 0,85, hoàn 0 BRL, trách nhiệm
  `platform`, hành động `INFORM_CUSTOMER_REFUND_ETA`.
- **Vì sao không chắc:**
  1. `case_status`: tôi chọn `no_action` vì policy nói không hoàn thêm. Nhưng vẫn có một hành động
     (báo khách ngày dự kiến), và GUIDE viết "`action_required` thì có hành động", nên đáp án có
     thể là `action_required`.
  2. Bên chịu trách nhiệm: refund đang chạy đúng quy trình, không ai có lỗi; tôi ghi `platform`
     (bên xử lý refund), đáp án có thể là `unknown` hoặc `payment_provider`.
  3. Mốc tính SLA: tôi tính từ `requested_at` + `processing_days` và so với `received_at` của
     khiếu nại; evidence còn có `expected_by` = 2017-10-02, trùng kết quả ở case này nhưng có thể
     lệch ở case khác.
- **Sẽ sửa thế nào:** không đoán theo cảm tính; khi có điểm scorer cho nhóm 9 case `refund_pending`,
  đổi `case_status` / `party_type` trong một nhánh của `_decide()` rồi chạy lại toàn bộ để so điểm
  thành phần "đúng nghiệp vụ" và "nhất quán", vì lựa chọn này áp cho cả 9 case cùng lúc.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Mỗi case trong bộ 100 chỉ có **đúng một** bất thường (phân bố 9 case cho mỗi loại, 10 cho `canceled_order_paid`), và chỉ 6 case có xung đột nguồn, đều ở trường ngày giao. Thứ tự ưu tiên trong `_candidates()` vì thế chưa từng bị thử với case có hai bất thường cùng lúc (ví dụ vừa trừ trùng vừa giao trễ), nên kết quả 100/100 PASS **không** chứng minh hệ chọn đúng vấn đề chính trên dữ liệu vận hành thật. Ngoài ra đơn `unavailable` không có item nào, nên `party_id` của seller là `null` ở 9 case |
| Lời khiếu nại sinh từ mẫu câu | 100 lời khách chỉ thuộc 18 mẫu câu tiếng Anh, nên bộ regex fallback phủ được 100 % và LLM khớp luật 92–97 / 100 case. Với tin nhắn thật (nhiều ngôn ngữ, mơ hồ, nhiều ý), regex sẽ rơi về `GENERAL_INQUIRY` nhiều hơn; khi đó hệ vẫn kết luận đúng các vấn đề mà evidence chứng minh, nhưng sẽ **bỏ sót `unsupported_claim`**, vì nhánh này cần biết khách đang kêu về giao hàng hay về tiền |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi chỉ là 503 độc lập từng lời gọi, độ trễ server gần 0, và **LLM không bị tiêm lỗi**. Vì vậy con số "3 lần thử che toàn bộ lỗi ở `fault=0.05`" chỉ đúng với lỗi độc lập; một sự cố kéo dài vài giây (lỗi liên tiếp) sẽ làm cả 3 lần thử cùng hỏng và số case hạ cấp tăng nhanh hơn mức 0,2³ = 0,8 % đo được. Các lớp kiểm soát LLM (failover, circuit breaker, rule fallback) chỉ được thử bằng `day26 simulate`, chưa được thử trên lần chạy thật vì OpenAI không lỗi lần nào (0 / 400 lời gọi qua 4 lần chạy) |
| Chấm bằng scorer so với đáp án có sẵn | Tôi chưa thấy điểm scorer; "verifier PASS 100/100" chỉ chứng minh output **nhất quán nội bộ** (tổng tiền, ref, trạng thái), không chứng minh đúng đáp án. Các lựa chọn không có trong đề (bên chịu trách nhiệm của `duplicate_charge` / `payment_mismatch` là `payment_provider`; `refund_pending` là `no_action`; `entity_id` là `payment_reference` cho dòng hoàn trừ trùng) có thể lệch đáp án ở cả nhóm 9 case cùng lúc. Kết quả cũng không nói gì về đánh giá của nhân viên chăm sóc khách hàng thật |

## 5. Ghi nhận hỗ trợ

- **AI dùng để làm bài:** Claude (Anthropic) qua Claude Code trong IDE. Phần Claude làm: cài môi
  trường (`.venv`, `.env`), tải dữ liệu, gọi thử MCP để khảo sát cấu trúc dữ liệu, chỉ ra vì sao bản
  nháp `workflow.py` đầu tiên không chạy được, viết `workflow.py` và `llm_provider.py`, chạy thử,
  soạn nháp `ARCHITECTURE.md`, mục 0 và các mục còn lại của báo cáo. Phần tôi làm: chọn dùng
  OpenAI, đặt yêu cầu "AI agent có kiểm soát và có báo cáo kiểm soát", duyệt dự đoán trước khi
  commit, duyệt từng commit, đọc và kiểm lại nội dung báo cáo. Tôi giải thích được từng hàm trong
  `workflow.py` (ví dụ `_choose_issue()` là nơi quyết định `primary_issue`).
- **AI là một phần của hệ thống:** OpenAI `gpt-4o-mini` (dự phòng `gpt-4o`) trong intake-agent, chỉ
  để phân loại lời khai; xem mục 7.
- **Tài liệu đã đọc:** `README.md`, `docs/GUIDE.md`, `RULES.md`, `RUBRIC.md`, `SUBMISSION.md`,
  `docs/mock-server.md`, `docs/resilience.md`, `contracts/schemas/l3a-output-v2.schema.json`,
  `contracts/schemas/trace-event-v1.schema.json`, mã nguồn `resilience.py`, `llm_gateway.py`,
  `trace.py`, `cli.py`.
- **Người đã trao đổi:** không trao đổi với ai.

## 6. Bonus (nếu làm)

Không làm bài nâng cao (MCP Apps, AG-UI).

## 7. Báo cáo kiểm soát AI agent

Yêu cầu: AI agent phải được dùng thật và chạy **có kiểm soát**. Thiết kế: LLM chỉ được làm một việc
(phân loại lời khai vào 8 loại); mọi quyết định về `primary_issue`, tiền hoàn, bên chịu trách nhiệm
và hành động là luật xác định trên evidence MCP và `get_policy`. Số đo lấy từ attributes của
intake-agent trong trace (`claim_source`, `llm_rule_agree`, `rule_category`,
`llm_order_ids_rejected`).

| Lớp kiểm soát | Cơ chế (code) | Số đo |
|---|---|---|
| Giới hạn quyền | LLM chỉ trả `claim_category`; `_candidates()` / `_decide()` không đọc output LLM ngoài nhãn này | So `final` (có LLM) với lần chạy chỉ dùng luật trên cùng 100 case: **0 case** khác `primary_issue`, `case_status`, tiền hoàn, `refund_lines`, nguyên nhân hay bên chịu trách nhiệm; chỉ 3 case khác confidence (−0,05) |
| Kiểm tra câu trả lời | `_validate_llm_claim`: đúng JSON, `claim_category` thuộc 8 giá trị, đúng kiểu số; sai thì tính là provider lỗi | 0 câu trả lời bị từ chối qua 4 lần chạy (400 lời gọi) |
| Chặn id do LLM đọc ra | MCP chỉ được gọi bằng `referenced_order_ids[0]`; id LLM trả mà ngoài danh sách bị đếm và bỏ | `llm_order_ids_rejected` = 0 ở mọi case |
| Đối chiếu với luật | Bộ regex `_RULES` chạy song song; lệch thì confidence −0,05 | LLM khớp luật 97, 92, 97, 97 / 100 qua `fault=0`, `fault=0.05`, `fault=0.2`, `final` |
| Failover, circuit breaker, timeout | `gpt-4o-mini` → `gpt-4o` → rule fallback; breaker 3 lỗi / 30 s; timeout 30 s | 400 / 400 lời gọi thành công ở model chính, 0 failover, 0 rule fallback; các nhánh lỗi được kiểm bằng `day26 simulate` (`llm_primary_down`, `llm_bad_json`, `llm_all_down`: naive crash, resilient OK / OK / FALLBACK) |
| Không lộ dữ liệu | Trace chỉ ghi nhãn và cờ, không ghi prompt hay câu trả lời | 0 prompt trong `traces/trace.jsonl` |

**LLM sai ở đâu.** Trong lần `final`, 3 case LLM phân loại khác luật:
`L3A_MOCK_036` (LLM: `NOT_RECEIVED`, luật: `GENERAL_INQUIRY`, câu "I paid … and never heard
back"), `L3A_MOCK_066` và `L3A_MOCK_081` (LLM: `CANCELED_CHARGED`, luật: `REFUND_NOT_RECEIVED`,
câu "was canceled and I still haven't received my refund"). Theo tôi, luật đúng ở cả 3: khách hỏi
về refund chứ không phải về việc bị trừ tiền. Cả 3 không đổi kết luận vì hai nhãn này thuộc cùng
nhóm vấn đề (`CLAIM_FAMILY`) và evidence (đơn không tồn tại, hoặc có refund `pending` / `failed`)
quyết định kết quả.

**LLM không tất định.** Cùng 100 lời khách, cùng model, số case khớp luật thay đổi 92–97 và tập case
lệch thay đổi giữa các lần chạy (lần `fault=0.2` lệch ở 036, 042, 091). Đây là lý do LLM không được
quyết định tiền hay trách nhiệm: nếu được, cùng một khiếu nại có thể nhận kết luận khác nhau giữa
hai lần chạy.

**Chi phí của LLM.** Thời gian chạy 100 case: khoảng 11 s khi chỉ dùng luật, 165–238 s khi bật LLM.
Với bộ dữ liệu mẫu câu này, LLM không làm đúng thêm case nào so với luật; giá trị của nó là phủ
được lời khách đa dạng hơn ở dữ liệu thật (xem mục 4), còn các lớp kiểm soát bảo đảm khi LLM sai
hay lỗi thì kết luận vẫn không đổi.
