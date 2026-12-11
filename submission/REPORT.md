# Báo cáo Day 25 · SRE cho dịch vụ LLM

**Nguyễn Minh Phương · 2A202603997**

Máy đo dùng Intel Core Ultra 5 125H (14 lõi, 18 luồng), Ubuntu 24.04.4 LTS, Python 3.12.3.

## Phần A — SLI, SLO và baseline

Availability là tỷ lệ request trả HTTP 200, với SLO 99% trong 30 ngày. SLI độ trễ là p95 TTFT trên các request thành công, với SLO ≤ 800 ms. TTFT gồm thời gian xếp hàng, xử lý prompt và các lần thử trước token đầu. TPOT đo thời gian trung bình giữa các token sau token đầu, giúp phân biệt chậm khi bắt đầu với chậm trong khi sinh nội dung. `good_rate` dùng mọi request làm mẫu số và chỉ tính request vừa thành công vừa có TTFT ≤ 800 ms.

Đoạn Python tính lại p95 từ `results/baseline.requests.jsonl` theo quy ước của harness.

```python
import json
from pathlib import Path

rows = Path("results/baseline.requests.jsonl").read_text().splitlines()
records = map(json.loads, rows)
ttft = sorted(r["ttft_ms"] for r in records if r["status"] == 200 and r["ttft_ms"] is not None)
print(len(ttft), ttft[int(0.95 * len(ttft))])
```

Bản cuối có 137 mẫu, chỉ số 130, p95 **170,3 ms** và thành công 100,00%. Bản khởi đầu có 137 mẫu, chỉ số 130, p95 170,4 ms và thành công 100,00%. Hai p95 đều khớp JSON tương ứng trong `results/` và `results/before/`.

Ngân sách lỗi là 1% × 43.200 phút = **432 phút** ngừng hoàn toàn nếu lưu lượng đều. Ở 300 request/phút, ngân sách là **129.600 request lỗi** trên 12.960.000 request.

## Phần B — Resilience dưới chaos

Mỗi ô lần lượt ghi tỷ lệ thành công, p95 TTFT của request thành công và số lượt gọi provider trên mỗi request. Mỗi hàng trung gian ghi phần thay đổi so với hàng liền trước. Bật retry theo status và mở lần thử thứ hai trong cùng một lượt để quan sát được tác động.

| Thay đổi và nguồn | errors | outage | ratelimit |
|---|---|---|---|
| Bản khởi đầu (`results/before/chaos.json`) | 76,81% / 154,3 ms / 1,000× | 0,00% / — / 1,000× | 85,19% / 177,6 ms / 1,000× |
| Status retry + hai lần thử (`results/steps/retry/chaos.json`) | 92,75% / 178,0 ms / 1,217× | 0,00% / — / 2,000× | 85,19% / 178,4 ms / 1,000× |
| Thêm full jitter (`results/steps/jitter/chaos.json`) | 94,20% / 194,6 ms / 1,232× | 0,00% / — / 2,000× | 85,19% / 173,7 ms / 1,000× |
| Thêm breaker (`results/steps/breaker/chaos.json`) | 89,86% / 193,8 ms / 1,174× | 0,00% / — / 0,174× | 80,25% / 177,8 ms / 0,914× |
| Thêm fallback (`results/steps/fallback/chaos.json`) | 100,00% / 161,0 ms / 1,290× | 100,00% / 89,8 ms / 1,174× | 80,25% / 157,6 ms / 0,975× |
| Bản cuối, thêm bucket, shedding và timeout 650 ms (`results/chaos.json`) | 100,00% / 158,2 ms / 1,290× | 100,00% / 89,6 ms / 1,174× | 80,25% / 157,6 ms / 0,975× |

Retry chỉ áp dụng cho 502, 503, 504 vì đây là lỗi upstream có khả năng tự hồi phục. Retry 400, 401, 403 hay 404 với cùng dữ liệu không xử lý được request sai hoặc thiếu quyền và làm tăng tải. Hai lần thử mỗi model giữ biên độ khuếch đại thấp trong khi fallback bổ sung cơ hội thành công. Full jitter lấy mẫu đều từ 0 đến trần tăng theo lũy thừa, bắt đầu ở 50 ms, tối đa 200 ms cho phần jitter. Nếu có chỉ dẫn từ provider, delay không thấp hơn `Retry-After`. Mốc này có thể dài hơn mục tiêu TTFT.

Breaker mở sau 3 lần gọi thất bại liên tiếp và sau 2 giây cho một request thăm dò. Thành công đưa breaker về closed, còn thất bại mở lại breaker. Model chính và fallback có breaker riêng. Gateway chỉ báo thành công hoặc thất bại cho breaker, nên breaker cũng đếm 429. Khi có fallback, gateway vẫn có thể thử model dự phòng sau lỗi mà policy không retry trong cùng model. Gateway chỉ gọi `allow()` một lần mỗi model rồi ghi kết quả từng lần thử. Vì vậy request đã được nhận có thể tiếp tục retry khi breaker vừa mở. Kết quả đến muộn từ lượt đã mở breaker không đổi được trạng thái của lượt mới. Timeout 650 ms giới hạn thời gian đợi I/O cho một lần gọi, trong khi ngân sách 800 ms là TTFT tính từ gateway và còn bao gồm backoff. Timeout socket không bảo đảm tổng TTFT luôn dưới 800 ms.

Khi chỉ thêm breaker, outage giảm còn 12 lượt gọi mà chưa phục vụ được request nào. Bản cuối có fallback cho 100,00% request outage thành công. Ở `errors`, fallback chiếm 14,49% lượt thành công. Các lượt đo dùng cùng kịch bản và seed. Thứ tự thread chạm provider có thể thay đổi giữa các lượt.

Với 429, fallback dùng chung quota theo API key. Provider trả `Retry-After` ít nhất 1 giây, nên request chờ thử lại thành công đã quá mốc 800 ms. Bản cuối không retry 429. Thành công / good rate là 80,25% / 80,25%, p95 157,6 ms và amplification 0,975× (`results/chaos.json`). Khi chỉ bật thêm retry 429, các số tương ứng là 81,48% / 77,78%, 335,0 ms và 0,975× (`results/steps/retry-429/chaos.json`). Amplification ở hai lượt bằng nhau. Tôi chọn bỏ retry 429 vì good rate cao hơn và TTFT thấp hơn trong lượt đo.

## Phần C — Công bằng giữa tenant và load shedding

Bucket tách theo tenant, nạp 9 token/giây, giữ tối đa 15 token và trừ 1 token/request. Công suất danh định từ thời gian giữ 6 slot là khoảng 16,3 req/s. Trong phép đo fairness, nếu `noisy` đến 30 req/s và `shop` đến 5 req/s, bucket giảm tải duy trì dự kiến còn khoảng 14 req/s. Tốc độ nạp vẫn cao hơn tải trung bình 8 req/s của baseline và chaos. Với burst 8, baseline thử nghiệm có 6 request bị chặn quota và availability chỉ đạt 95,62% (`results/steps/burst-8/baseline.json`). Burst 15 hấp thụ được cụm tải ngắn mà vẫn giữ giới hạn tốc độ nạp, còn giới hạn 12 request đang xử lý chặn hàng đợi dài khi có nhiều tenant cùng burst. Với model chính, 12 request tương đương khoảng hai lượt 6 slot. Giới hạn cố định cũng tiếp tục nhận mẫu mới khi độ trễ trước đó cao.

`shop.good_rate` từ 11,11% lên 94,44% và p95 TTFT từ 9685,5 ms xuống 354,5 ms. `noisy.good_rate` từ 6,89% lên 31,80% và good rate chung từ 7,33% lên 38,42% (`results/before/fairness.json`, `results/fairness.json`). Khi tắt shedding nhưng giữ bucket, `shop.good_rate` vẫn là 94,44% nhưng p95 lên 1373,4 ms (`results/steps/bucket/fairness.json`). Log `results/fairness.requests.jsonl` của bản cuối có 201 lần chặn quota và 9 lần shedding.

Gateway trả 429 với `tenant_rate_limit` khi cạn bucket, và 503 với `shed` khi vượt ngưỡng admission. Phản hồi sớm giải phóng tài nguyên cho request còn cơ hội đạt SLO. Gateway kiểm tra và tăng bộ đếm ở hai bước riêng, vì vậy một nhóm request đồng thời có thể lọt qua cùng một lần kiểm tra.

Với 3 replica giữ bucket độc lập, một tenant phân tán đủ tải có thể dùng đến 3 lần rate và burst. Trong production, Redis dùng chung với Lua có thể nạp, kiểm tra và trừ quota nguyên tử theo tenant. Nên tính theo token đầu vào và đầu ra, giữ trước quota đầu ra theo `max_tokens` rồi hoàn phần chưa dùng sau khi stream kết thúc.

## Phần D — Capacity, đầu gối và định luật Little

Open-loop tiếp tục phát request khi provider bận. Harness đánh dấu đầu gối ở bậc đầu tiên có `good_rate` dưới 99%. Goodput đếm request tốt trên thời gian phát tải, kể cả request hoàn tất sau lúc ngừng phát.

| Offered (req/s) | Goodput starter (req/s) | Goodput cuối (req/s) | TTFT p95 cuối (ms) |
|---:|---:|---:|---:|
| 4 | 3,50 | 3,50 | 153,8 |
| 8 | 6,33 | 6,33 | 187,8 |
| 12 | 11,83 | 11,83 | 380,9 |
| 16 | 17,50 | 17,00 | 458,8 |
| 20 | 8,33 | 16,17 | 511,9 |
| 24 | 8,83 | 16,67 | 516,3 |
| 28 | 3,17 | 17,00 | 508,2 |

Đầu gối theo `good_rate` chuyển từ 20 xuống 16 req/s. Bản cuối chấp nhận từ chối sớm nên goodput ở bậc 28 req/s vẫn là 17,00 req/s, bằng 100,00% đỉnh 17,00 req/s, đạt mốc 80%. Nguồn số đo là `ramp.csv` và `ramp_meta.json` trong `results/` và `results/before/`.

Với 32 token, thời gian giữ slot danh định của `main-large` là 120 ms + 31 × 8 ms = 368 ms, cho trần 6 / 0,368 ≈ 16,3 req/s. Trung bình `total_ms` của baseline starter là 385,4 ms (`results/before/baseline.requests.jsonl`), tương đương 6 / 0,3854 ≈ 15,57 req/s nếu dùng làm đại diện cho thời gian giữ slot. Số đo này gồm cả hàng đợi và HTTP. Ở bản cuối, đỉnh đo được là 17,00 req/s. Đỉnh của bản khởi đầu là 17,50 req/s, cao hơn ước lượng vì cửa sổ phát ngắn, lượng đến ngẫu nhiên và harness vẫn tính request hoàn thành sau cửa sổ.

Bậc tải cao nhất vẫn đạt cả hai mục tiêu trong lượt đo cuối là 12 req/s (100,00% thành công, p95 380,9 ms, `results/ramp.csv`). Ước lượng 60 req/s cần ⌈60/12⌉ = 5 replica provider với tải cân bằng và 6 replica để chịu mất một replica. Giả định phân bố prompt/output, số slot và quota gần cấu hình lab. Dùng ít nhất 2 replica gateway để tránh điểm lỗi đơn, với quota dùng chung. Chưa đo riêng trần gateway nên cần benchmark để xác nhận số replica gateway cho 60 req/s.

## Phần E — Cảnh báo, runbook và postmortem

Burn rate bằng tỷ lệ lỗi chia cho 0,01. Luật cần cả cửa sổ dài lẫn ngắn vượt ngưỡng. Cửa sổ dài lọc spike ngắn, còn cửa sổ ngắn xác nhận sự cố còn tiếp diễn. Với lưu lượng đều, phần ngân sách tiêu ở ngưỡng là burn rate × số giờ cửa sổ dài / 720 giờ.

| Luật | Cửa sổ dài / ngắn | Ngưỡng | Ngân sách ở ngưỡng |
|---|---:|---:|---:|
| `page-fast` | 60 / 5 phút | 14,4× | 2% |
| `page-slow` | 360 / 30 phút | 6× | 5% |
| `ticket-chronic` | 4.320 / 360 phút | 1× | 10% |

Replay page `fast_burn` sau 34 phút, `slow_burn` sau 273 phút và mở ticket `chronic` sau 2200 phút. Không page `chronic` hay `blip`. Có 0 page nhiễu (`results/alerts.json`). Replay dùng trọng số lưu lượng theo phút nên tỷ lệ tiêu ngân sách thực tế còn phụ thuộc giờ xảy ra sự cố.

**Runbook cho `page-fast`**

1. Xác nhận burn ở cả hai cửa sổ và kiểm tra tỷ lệ HTTP 200, TTFT p95/p99, TPOT, request in-flight. Dùng `status`, `reason`, `tenant`, `model`, `fallback` và `attempts` trong log để khoanh vùng. Ghép `correlation_id` với `trace_id` trong span khi cần theo dõi từng request.
2. Nếu lỗi tập trung ở model chính, xác nhận fallback còn công suất rồi chuyển tải từng phần. Nếu lỗi tập trung ở một tenant, siết quota tenant đó. Khi số lượt thử và hàng đợi cùng tăng, giảm retry và siết admission. Nếu thời điểm lỗi trùng bản triển khai, đánh giá rollback. Dùng `/readyz` để kiểm tra khả năng nhận tải của replica và `/healthz` để kiểm tra tiến trình.
3. Báo Incident Commander và liên hệ provider nếu burn cửa sổ ngắn vẫn cao sau giảm thiểu, fallback cũng lỗi hoặc tenant trọng yếu bị ảnh hưởng. Theo dõi thành công và TTFT khi trả tải về bình thường. Đóng sự cố khi cửa sổ ngắn hạ dưới ngưỡng ổn định, các SLI hồi phục và đã ghi việc theo dõi còn lại.

**Postmortem mô phỏng · `fast_burn`**

- **Tác động và timeline.** Từ phút 7800 đến 7860 trong replay, lỗi danh định là 25,00% và tiêu 4,66% ngân sách 30 ngày. Luật mới phát page ở phút 7834, sau 34 phút. Luật cũ page sau 0 phút nhưng có 5 page nhiễu (`results/alerts.json`, `results/before/alerts.json`).
- **Giả thuyết nguyên nhân.** Model chính có thể suy giảm vào giờ cao điểm và retry có thể tăng áp lực trước khi fallback gánh tải. Timeline replay chỉ mô phỏng tỷ lệ lỗi. Muốn kiểm chứng cần xem tỷ lệ lỗi, hàng đợi và số lần thử theo model.
- **Điều làm tốt và điểm cần cải thiện.** Luật nhiều cửa sổ bắt được sự cố kéo dài và lọc spike. Độ trễ phát hiện vẫn đáng kể so với thời lượng sự cố, vì vậy cần theo dõi cả tín hiệu upstream sớm hơn.
- **Việc khắc phục.** SRE diễn tập outage và xác nhận runbook. Nhóm Gateway kiểm thử chuyển fallback và mức khuếch đại. Nhóm Observability bổ sung biểu đồ lỗi, TTFT và số lần thử theo model và tenant.

## Ghi chú dùng AI

Codex hỗ trợ đọc đề và harness, triển khai policy, chạy kiểm thử, đo từng cấu hình và hoàn thiện báo cáo. Số liệu được đối chiếu với JSON/CSV của harness. P95 baseline được tính lại từ JSONL. `labkit` kiểm tra kết quả khớp SHA-256 của policy và luật cảnh báo dùng khi đo.
