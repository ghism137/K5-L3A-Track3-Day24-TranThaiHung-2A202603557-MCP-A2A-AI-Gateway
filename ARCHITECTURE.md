# Architecture Record · Day 26 · Track 3

Trần Thái Hưng · 2A202603557. Mô tả đúng code trong `src/student_agent/workflow.py` (commit
`08ed978`, `workflow_sha=aed983b583ae`) và `src/student_agent/llm_provider.py`. Không ghi prompt bí
mật hay chain-of-thought; prompt phân loại nằm công khai trong `workflow.py` (`LLM_SYSTEM_PROMPT`).

## 1. System overview

Nguyên tắc thiết kế: **evidence quyết định, lời khách chỉ là giả thuyết, LLM chỉ được phân loại lời
khai**. Mọi số tiền, bên chịu trách nhiệm và `primary_issue` do luật xác định tính từ evidence MCP
và nội dung `get_policy`.

```mermaid
flowchart TB
    IN[/"inputs/CASE_ID.json"/] --> CO["Coordinator · solve_case()"]
    CO -- "READ_COMPLAINT (song song)" --> IA["intake-agent<br/>LLM gpt-4o-mini + regex rules"]
    CO -- LOOKUP_ORDER --> OA["order-agent<br/>get_order, get_order_items"]
    OA -- "ORDER_FOUND?" --> CO
    CO -- "CHECK_PAYMENTS" --> PA["payment-agent<br/>get_payments"]
    CO -- "CHECK_REFUNDS (có điều kiện)" --> RA["refund-agent<br/>get_refunds"]
    CO -- "CHECK_SHIPMENT (có điều kiện)" --> SA["shipment-agent<br/>get_shipment"]
    IA -- "CLAIM_CATEGORY" --> CO
    PA & RA & SA -- handoff --> CO
    CO -- "GET_POLICY_TOPIC" --> PO["policy-agent<br/>get_policy(topic)"]
    PO -- "policy_decided" --> CO
    CO -- VERIFY_OUTPUT --> VE["verifier<br/>không gọi tool"]
    VE -- "PASS / DOWNGRADED_*" --> OUT[/"outputs/ · traces/trace.jsonl"/]
    OA & PA & RA & SA & PO -- "try_call" --> RG["ResilientGateway<br/>idempotency · retry 3 · timeout"]
    RG -- "MCP + Bearer key" --> SRV[("MCP Evidence Gateway")]
    IA -- "complete()" --> LG["LLMGateway<br/>validate · failover · breaker · rule fallback"]
```

Luồng một case (CLI ghi `case_received` trước và `case_finalized` sau):

1. Coordinator giao `READ_COMPLAINT` cho intake-agent và **chạy nó song song** với order-agent (LLM
   chậm hơn MCP nhiều).
2. order-agent tra đơn. Đơn không tồn tại (`found=false`) hoặc tra lỗi → dừng, kết luận
   `insufficient_evidence` và trích dẫn chính evidence vắng mặt đó.
3. Chờ lời khai đã phân loại, rồi giao song song (`asyncio.gather`) cho payment, refund, shipment
   theo điều kiện ở mục 3.
4. Coordinator liệt kê mọi vấn đề mà evidence chứng minh được (`_candidates`), dùng loại lời khai để
   chọn một (`_choose_issue`).
5. policy-agent lấy luật cho loại vấn đề đó; coordinator tính tiền, trách nhiệm, hành động
   (`_decide`).
6. Ghép output (`_build_output`), verifier kiểm invariant (`_verify`); trượt thì hạ cấp
   (`_downgrade`).

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff | Tool được gọi |
| --- | --- | --- | --- | --- |
| Coordinator (`solve_case`) | `case` (input), handoff của các agent | Giao việc, chọn `primary_issue` từ evidence, gọi policy, ghép output | `task_assigned` cho từng agent; output cuối | **Không gọi tool** |
| intake-agent | `customer_message`, `referenced_order_ids` | Phân loại lời khai vào 8 loại (`CLAIM_CATEGORIES`), đọc số tiền và số ngày trễ khách nêu. Không đọc evidence, không quyết định tiền | `handoff CLAIM_<CATEGORY>` + attributes kiểm soát | **Không gọi MCP**; chỉ gọi LLM qua `LLMGateway` |
| Order/item | `order_id` = `referenced_order_ids[0]` | Đơn có tồn tại không, trạng thái, item, seller, tiền hàng + phí ship | `ORDER_<STATUS>`, `ORDER_NOT_FOUND`, `ORDER_LOOKUP_FAILED` | `get_order`, `get_order_items` |
| Payment | `order_id` | Các lần capture, tổng đã trả, trùng (cùng `authorization_id` và cùng số tiền), thu thừa, trả nhiều phần hợp lệ | `PAYMENTS_DUPLICATE_CAPTURE` / `_ABOVE_ORDER_TOTAL` / `_SPLIT_MATCH_TOTAL` / `_CONSISTENT` / `_LOOKUP_FAILED` | `get_payments` |
| Refund | `order_id` | Trạng thái các refund (`pending`, `failed`) | `REFUND_<STATUS>` / `REFUND_NONE` / `REFUNDS_LOOKUP_FAILED` | `get_refunds` |
| Shipment | `order_id` | Ngày giao, ngày bàn giao cho hãng, trễ bao nhiêu ngày lịch, lỗi seller hay vận chuyển, xung đột với order | `DELIVERED_LATE` / `DELIVERED_ON_TIME` / `NOT_DELIVERED` / `SHIPMENT_NOT_FOUND` / `SHIPMENT_LOOKUP_FAILED` | `get_shipment` |
| Policy | `topic` do coordinator chọn | Lấy luật nghiệp vụ; báo luật nào được áp | `POLICY_<TOPIC>_OK/FAILED`, `policy_decided RULE_<CAUSE>` | `get_policy(topic)` |
| Verifier | output nháp + tập ref đã nhận trong case | Kiểm 9 invariant (mục 6) | `verification_completed PASS` hoặc `DOWNGRADED_<lý do>` | **Không gọi tool** |

Không agent nào gọi `get_seller`, `get_customer`, `get_product`: dữ liệu cần (seller_id, giá, phí
ship, `shipping_limit_date`) đã có trong `get_order_items`, nên không mở thêm quyền.

## 3. Giao tiếp giữa các agent

**Envelope.** Các agent chạy trong cùng tiến trình và chia sẻ một `CaseContext` cho một case:
`case` (input), `gateway`, `trace`, `evidence` (key là tên tool hoặc `policy:<topic>`),
`received_refs` (tập ref server đã cấp trong case này), `failures` (tool nào lỗi, loại lỗi). Agent
không trả dữ liệu tự do cho coordinator: nó ghi evidence vào context và trả **một decision code**
qua `handoff`. Lời khai đi qua dataclass `Claim` (loại, số tiền, số ngày, nguồn phân loại, cờ kiểm
soát).

**Correlation.** Mọi lời gọi MCP truyền `case_id` của case đang xử lý; idempotency key gồm
`(case_id, tool, args)` nên evidence không bao giờ dùng chéo case. Mọi trace event mang `case_id`.

**Điều kiện giao việc (handoff).**

| Agent | Được giao khi |
| --- | --- |
| intake-agent | Luôn luôn, đầu tiên |
| order-agent | Có `referenced_order_ids`; không có thì kết luận `insufficient_evidence` ngay |
| payment-agent | Đơn tồn tại |
| refund-agent | Đơn tồn tại và (`order_status` ∈ {canceled, unavailable} hoặc lời khai là `REFUND_NOT_RECEIVED` / `CANCELED_CHARGED`) |
| shipment-agent | Đơn tồn tại và (`order_status` ∉ {canceled, unavailable} hoặc lời khai là `LATE_DELIVERY` / `NOT_RECEIVED`) |
| policy-agent | Sau khi chọn vấn đề: topic theo bảng `POLICY_TOPIC`; thêm `data_sources` khi có xung đột nguồn |
| verifier | Luôn luôn, cuối cùng |

**Timeout và vòng lặp.** Mỗi lời gọi MCP có `call_timeout` 60 s và tối đa 3 lần thử
(`RetryPolicy`); mỗi lời gọi LLM có timeout `LLM_TIMEOUT_SECONDS=30`. Luồng là một DAG cố định
(mỗi agent được giao **tối đa một lần** mỗi case, policy-agent tối đa hai topic), không có vòng lặp
hỏi lại. Khi xong case, coordinator gọi `gateway.forget_case(case_id)`.

**Trace.** Chỉ ghi sự kiện quan sát được: `task_assigned` (target, decision code),
`tool_result_consumed` (tool, `evidence_refs`), `handoff` (decision code), `policy_decided`
(rule code, ref policy), `verification_completed`. Với intake-agent, attributes chỉ gồm nhãn và cờ
(`claim_source`, `rule_category`, `llm_rule_agree`, `llm_order_ids_rejected`); **không ghi prompt
hay câu trả lời của LLM**.

## 4. Evidence lifecycle

1. **Gọi.** Agent gọi `_fetch()` → `gateway.try_call(tool, case_id=..., **args)`. `try_call` không
   raise: trả `ToolOutcome(ok, evidence, error_kind, message)`.
2. **Validate.** `EvidenceGateway.call` (hạ tầng) đã kiểm response theo
   `mcp-evidence-response-v1.schema.json`; response sai hợp đồng thành `INVALID_RESPONSE` và
   không bao giờ được dùng.
3. **Lưu.** Chỉ khi `ok`: lưu evidence vào `ctx.evidence`, thêm `evidence["evidence_ref"]` vào
   `ctx.received_refs`, và emit `tool_result_consumed` (actor = agent đã dùng nó). Code **không bao
   giờ tạo, sửa hay ghép chuỗi `evidence_ref`**.
4. **Vắng mặt cũng là evidence.** `data.found=false` (ví dụ đơn không tồn tại) được lưu và trích dẫn
   khi kết luận `insufficient_evidence`.
5. **Map vào output.** Mỗi `primary_issue` có danh sách domain cần trích dẫn (`REQUIRED_DOMAINS`,
   theo bảng 11 loại của GUIDE) cộng ref của policy đã áp, cộng `policy:data_sources` nếu có xung
   đột. Output chỉ trích những ref đó, không trích evidence không hỗ trợ kết luận.
   `claim_assessments[0]` liên kết lời khai với cùng tập ref và verdict `supported` /
   `partially_supported` / `unsupported` / `insufficient_evidence`.
6. **Không tái sử dụng.** Evidence nằm trong `CaseContext` của một case; cache của gateway được xoá
   bằng `forget_case` khi case xong.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Vì agent dùng `try_call`, hết retry **không** thành fallback của CLI: agent ghi `failures`, verifier gặp `SOURCE_UNAVAILABLE` và hạ cấp case (`needs_investigation`, confidence ≤ 0,3, `ESCALATE_TO_MANUAL_REVIEW`). Nếu tool lỗi là `get_order` thì case thành `insufficient_evidence`. Đo ở `fault=0.2`: 4 request hỏng → 4 case hạ cấp, 0 fallback | `handoff <AGENT>_LOOKUP_FAILED`, `verification_completed DOWNGRADED_SOURCE_UNAVAILABLE` |
| Not found | Không: cache âm theo idempotency key | Entity thuộc case nhưng không có → server trả `found=false` (không phải lỗi), dùng làm bằng chứng vắng mặt → `insufficient_evidence`, confidence 0,3 | `handoff ORDER_NOT_FOUND` |
| Entity ngoài phạm vi case | Không (`invalid_request`) | Phòng ngừa: MCP chỉ được gọi bằng `referenced_order_ids[0]`, **không bao giờ** bằng id do LLM đọc ra | attribute `llm_order_ids_rejected` |
| Response sai evidence contract | Không | Không dùng dữ liệu đó; agent ghi `failures`, verifier hạ cấp | `DOWNGRADED_SOURCE_UNAVAILABLE` |
| LLM lỗi / timeout / JSON hỏng / ngoài enum | Failover `gpt-4o-mini` → `gpt-4o`, circuit breaker (3 lỗi liên tiếp → bỏ qua 30 s) trong `llm_gateway.py`; validator `_validate_llm_claim` coi câu trả lời sai enum/kiểu là lỗi provider | Rule fallback bắt buộc: bộ regex `_RULES` cho cùng 8 loại lời khai. Kết luận nghiệp vụ không đổi vì LLM không quyết định nó | attribute `claim_source = rule_fallback` |
| LLM phân loại khác bộ luật | Không | Vẫn dùng nhãn LLM để ưu tiên, nhưng evidence quyết định; confidence −0,05 | attribute `llm_rule_agree = false` |
| Source conflict | Không | Shipment-agent so ngày lịch của 3 cặp trường order/shipment (ngày giao, ngày bàn giao, ngày hẹn). Có lệch → policy-agent lấy `get_policy("data_sources")`; luật nói carrier tracking có thẩm quyền thì chọn `shipment.*`, ghi `data_conflicts` (`resolution_code = CARRIER_TRACKING_AUTHORITATIVE`), confidence 0,85. Policy không trả luật → `selected_source = null`, `UNRESOLVED_NEEDS_REVIEW` | `policy_decided DATA_SOURCE_SHIPMENT` / `DATA_SOURCE_UNKNOWN` |
| Invalid specialist result | Không | Policy thiếu khoá luật cần thiết (`POLICY_REQUIRED_KEYS`) → không tự áp luật: `needs_investigation`, confidence ≤ 0,4. Refund `pending` đã quá hạn SLA → `needs_investigation`, confidence 0,5. Output trượt invariant → verifier hạ cấp, **không sửa số cho đẹp** | `policy_decided POLICY_RULE_MISSING`, `RULE_REFUND_PAST_SLA`, `verification_completed DOWNGRADED_<lý do>` |

Kiểm thử offline: `day26 simulate` (11 kịch bản; naive crash ở 8, resilient không crash kịch bản
nào) và `pytest`. Retry có giới hạn và idempotent; không chuyển missing evidence thành dữ liệu phỏng
đoán.

## 6. Verification invariants

Verifier (`_verify`) không gọi tool. Kiểm trước khi chốt:

| # | Invariant | Mã khi trượt |
| --- | --- | --- |
| 1 | Tổng `refund_lines[].amount_brl` = `recommended_refund_brl` (làm tròn 2 chữ số) | `REFUND_LINES_SUM_MISMATCH` |
| 2 | Mọi `evidence_ref` trong output ∈ tập ref server cấp **trong case này** (evidence ownership) | `REF_NOT_ISSUED_IN_CASE` |
| 3 | Có ít nhất một ref được trích dẫn | `NO_EVIDENCE_CITED` |
| 4 | `case_status = no_action` thì không hoàn tiền | `NO_ACTION_WITH_REFUND` |
| 5 | `case_status = action_required` thì có `resolution_actions` | `ACTION_REQUIRED_WITHOUT_ACTION` |
| 6 | `insufficient_evidence` đi với confidence ≤ 0,4 và không hoàn tiền | `INSUFFICIENT_EVIDENCE_TOO_CONFIDENT` |
| 7 | Có hoàn tiền thì phải trích ref của policy đã áp (responsibility/action có căn cứ) | `REFUND_WITHOUT_POLICY` |
| 8 | Không nguồn nào lỗi trong case | `SOURCE_UNAVAILABLE` |
| 9 | `affected_entities.order_ids` ⊆ `referenced_order_ids` (entity scope) | `ENTITY_OUTSIDE_CASE` |

Schema output do CLI kiểm (`contracts.validate_output`) trước khi ghi file. Confidence nằm trong
[0, 1] theo bảng: 0,9 (evidence khớp lời khai, gồm cả `valid_split_payment`), 0,85 (xung đột nguồn
đã giải bằng policy, hoặc `refund_pending` trong hạn), 0,8 (`unsupported_claim`), 0,7 (evidence chỉ
ra vấn đề khác lời khai), 0,5 (`refund_pending` quá hạn), 0,3 (`insufficient_evidence`), −0,05 khi
LLM và luật lệch nhau.

**Hạ cấp khi trượt** (`_downgrade`): giữ nguyên evidence và luận điểm, chuyển
`case_status = needs_investigation`, confidence ≤ 0,3, thêm `ESCALATE_TO_MANUAL_REVIEW` và cause
`VERIFIER_<lý do>`.

## 7. Reproducibility

| Mục | Giá trị |
| --- | --- |
| Python | 3.11.14 (`.venv`) |
| Phụ thuộc | `pip install -e ".[dev,llm]"` theo `pyproject.toml` (mcp 2.3.0, httpx2 2.18.1, jsonschema 4.26.0) + `pip install "openai>=1.60,<3"` (đã dùng 2.54.0; chưa nằm trong `pyproject.toml`) |
| LLM | `LLM_PROVIDER=openai`, `LLM_MODEL=gpt-4o-mini`, `LLM_SECONDARY_MODEL=gpt-4o`, `LLM_TIMEOUT_SECONDS=30`, `response_format=json_object`, `max_completion_tokens=1000`, SDK `max_retries=0` (gateway lo failover), không đặt temperature. Key trong `.env` (`OPENAI_API_KEY`), không commit |
| Chạy không có LLM | Để trống `LLM_PROVIDER` → chỉ dùng regex; kết luận nghiệp vụ giống hệt (đã đối chiếu 100/100 case) |
| Concurrency | CLI xử lý các case **tuần tự**; trong một case, intake-agent chạy song song với order-agent, payment/refund/shipment chạy song song bằng `asyncio.gather` |
| Ngẫu nhiên | Server tiêm lỗi với RNG không cố định seed; jitter của retry cũng không cố định → `retries`/`failures` dao động giữa các lần chạy cùng `fault`. LLM không tất định: tỉ lệ khớp luật đo được 97, 92, 97, 97 / 100 qua 4 lần chạy |
| Lệnh | `day26 mock-server [--fault-rate F]` (terminal riêng), `day26 run --note "..."`, `day26 validate`, `day26 package`, `day26 verify --mssv 2A202603557` |
| Thời gian | Khoảng 165–238 s cho 100 case khi bật LLM (khoảng 11 s khi chỉ dùng luật); 470 lời gọi MCP ở fault 0 |
| Windows | Đặt `PYTHONUTF8=1` để test và CLI đọc file UTF-8 đúng |
