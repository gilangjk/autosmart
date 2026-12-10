# Arsitektur Sistem: Integrasi Qiscus → AutoSmart CRM

Dokumen ini menjelaskan bagaimana sistem dibangun: komponennya, alur datanya, dan alasan di balik setiap keputusan desain. Untuk cara menjalankan, lihat [README](../README.md). Untuk pengujian manual per skenario, lihat [TEST_CASES.md](TEST_CASES.md).

---

## 1. Gambaran besar

Sistem terdiri dari **dua service** yang berdiri sendiri, keduanya ditulis dengan Python 3.9 standard library (tanpa dependency eksternal):

| Service | Port | Peran |
|---|---|---|
| **Middleware** | 5050 | Menerima webhook *New Session* dari Qiscus, mengubahnya menjadi lead, lalu mengirimkannya ke CRM dengan aman. |
| **Mock CRM** | 4000 | Tiruan CRM AutoSmart sesuai Appendix B, termasuk perilaku buruknya (lambat, 503, 429, tanpa cek duplikat), plus halaman *leads view*. |

```mermaid
flowchart LR
    C(["Pelanggan<br/>WA / FB / IG / lainnya"]) --> Q["Qiscus Omnichannel"]
    Q -- "POST webhook<br/>New Session" --> MW

    subgraph MW ["Middleware :5050"]
        direction TB
        H["HTTP Handler<br/>server.py"] --> M["Mapping + Normalisasi<br/>mapping.py · phone.py"]
        M --> S[("Event Store<br/>store.py<br/>data/middleware_events.json")]
        S --> W["Delivery Worker<br/>worker.py<br/>(thread background)"]
        W --> CL["CRM Client<br/>crm_client.py"]
        A["Admin API<br/>/admin/events · replay · fix-phone · resolve"] --> S
    end

    CL -- "POST /api/leads<br/>Bearer token" --> CRM

    subgraph CRM ["Mock CRM :4000"]
        direction TB
        API["API /api/leads<br/>server.py · validation.py"] --> LS[("Lead Store<br/>data/crm_leads.json")]
        SC["Skenario chaos<br/>X-Mock-Scenario · /_mock/scenarios"] -.-> API
        V["Leads View<br/>/leads (HTML)"] --> LS
    end

    OPS(["Admin / Sales Ops"]) --> A
    OPS --> V
```

**Ide utamanya:** middleware memisahkan dua pekerjaan yang punya kecepatan berbeda.

1. **Menerima** webhook dari Qiscus. Ini harus cepat (Qiscus hanya menunggu ±5 detik).
2. **Mengirim** lead ke CRM. Ini bisa lambat (sampai 10 detik) atau gagal.

Di antara keduanya ada **Event Store** yang tahan restart. Webhook yang sudah dicatat di sana tidak akan hilang, apa pun yang terjadi pada CRM.

---

## 2. Komponen middleware

| File | Tanggung jawab | Requirement |
|---|---|---|
| `middleware/server.py` | HTTP server, routing, konfigurasi dari env var, menjawab Qiscus. Tidak pernah memanggil CRM secara langsung. | R4 |
| `middleware/mapping.py` | Mengubah payload Qiscus menjadi field lead CRM: nama, source (`wa`→`whatsapp`, channel tak dikenal → `other`), pesan pertama (termasuk caption gambar), `external_ref`, `created_at`. Juga membuat **idempotency key** dan **customer key**. | R1, R3 |
| `middleware/phone.py` | Normalisasi nomor telepon ke format E.164 untuk MY/SG/ID, dengan negara default yang bisa diatur (`DEFAULT_COUNTRY=MY`). Tidak pernah menebak: nomor yang meragukan ditolak. | R2 |
| `middleware/store.py` | Penyimpanan event (JSON file, ditulis atomik). Menjadi sumber kebenaran untuk dedupe, antrean retry, dead-letter, dan aturan *returning customer*. | R3, B1 |
| `middleware/worker.py` | Thread background yang mengirim event `pending` ke CRM, dengan exponential backoff + jitter, menghormati `Retry-After`, dan memindahkan event yang gagal permanen ke dead-letter. | R4, B1 |
| `middleware/crm_client.py` | Satu-satunya kode yang berbicara ke CRM. Tidak pernah melempar exception; setiap hasil diklasifikasikan menjadi `CREATED`, `RETRY`, `FATAL`, atau `UNCERTAIN`. | R4 |

### Endpoint middleware

| Method & path | Fungsi |
|---|---|
| `POST /webhooks/qiscus/new-session` | Pintu masuk webhook Qiscus. Opsional dilindungi `WEBHOOK_SECRET`. |
| `GET /admin/events[?status=...]` | Melihat semua event atau yang berstatus tertentu (misalnya `dead`, `needs_review`). |
| `POST /admin/replay` | Mengembalikan event `dead` ke antrean (semua, atau `{"keys":[...]}` tertentu). |
| `POST /admin/fix-phone` | Admin memperbaiki nomor telepon event `needs_review`, lalu event dikirim ulang. |
| `POST /admin/resolve` | Admin menutup event `dead` / `needs_review` **tanpa** mengirim ke CRM (misalnya lead ternyata sudah ada, atau spam). Wajib ada `note`; `lead_id` opsional. |
| `GET /healthz` | Cek hidup + jumlah event per status. |

---

## 3. Alur sebuah webhook (happy path)

```mermaid
sequenceDiagram
    autonumber
    participant Q as Qiscus
    participant H as Middleware Handler
    participant S as Event Store
    participant W as Delivery Worker
    participant CRM as AutoSmart CRM

    Q->>H: POST /webhooks/qiscus/new-session
    H->>H: parse JSON, mapping (R1), normalisasi phone (R2)
    H->>S: accept(key, lead)  [cek dedupe + returning customer]
    S-->>H: "queued" (status = pending, tersimpan di disk)
    H->>W: schedule(key)
    H-->>Q: 202 Accepted  (± milidetik)
    Note over Q,H: Qiscus selesai di sini. Tidak menunggu CRM.

    W->>CRM: POST /api/leads (timeout 15 dtk)
    CRM-->>W: 201 {"id": "LD-000123"}
    W->>S: status = created, lead_id = LD-000123
```

Poin penting: **Qiscus mendapat jawaban sebelum CRM dipanggil.** Selama event sudah tersimpan di Event Store, kami sudah bertanggung jawab atas lead itu. Lambat atau matinya CRM tidak pernah membuat Qiscus timeout.

### Keputusan di langkah `accept`

Sebelum event masuk antrean, Event Store memutuskan (secara atomik, di bawah lock) apa yang harus terjadi:

```mermaid
flowchart TD
    IN["Webhook masuk"] --> J{"JSON valid &<br/>payload.from ada?"}
    J -- tidak --> R400["400 rejected"]
    J -- ya --> T{"webhook_type =<br/>NEW_SESSION?"}
    T -- tidak --> IGN["200 ignored"]
    T -- ya --> D{"idempotency key<br/>sudah pernah ada?"}
    D -- ya --> DUP["200 duplicate<br/>(tidak ada lead baru)"]
    D -- tidak --> P{"phone WA bisa<br/>dinormalisasi?"}
    P -- tidak --> NR["200 needs_review<br/>(tunggu admin fix-phone)"]
    P -- ya --> RC{"customer sama punya lead<br/>aktif < 30 hari?"}
    RC -- ya --> SK["200 skipped_returning_customer<br/>(merujuk lead lama)"]
    RC -- tidak --> AC["202 accepted<br/>→ antrean worker"]
```

---

## 4. Siklus hidup event (state machine)

Setiap webhook menjadi satu **event** dengan satu status. Statusnya bisa dilihat lewat `/admin/events`.

```mermaid
stateDiagram-v2
    [*] --> pending: webhook diterima (202)
    [*] --> needs_review: phone tidak valid
    [*] --> skipped: returning customer < 30 hari
    [*] --> ignored: bukan event New Session

    needs_review --> pending: POST /admin/fix-phone
    needs_review --> skipped: phone hasil koreksi milik customer lama

    pending --> pending: 429 / 5xx / CRM mati → retry dengan backoff
    pending --> created: CRM jawab 201
    pending --> dead: retry habis (5x) / 400 / 401 / timeout (UNCERTAIN)

    dead --> pending: POST /admin/replay
    dead --> resolved: POST /admin/resolve
    needs_review --> resolved: POST /admin/resolve
    resolved --> [*]
    created --> [*]
```

| Status | Arti | Tindakan yang dibutuhkan |
|---|---|---|
| `pending` | Di antrean atau sedang menunggu retry. | Tidak ada, worker yang mengurus. |
| `created` | Lead sudah ada di CRM (`lead_id` terisi). | Tidak ada. |
| `dead` | Worker menyerah. `last_error` menjelaskan alasannya. | Admin cek, lalu `/admin/replay` atau `/admin/resolve`. |
| `needs_review` | Nomor telepon tidak bisa dinormalisasi dengan yakin. | Admin `/admin/fix-phone`, atau `/admin/resolve` kalau spam. |
| `resolved` | Ditutup admin tanpa dikirim, dengan catatan alasan. `last_error` lama tetap disimpan sebagai jejak audit. | Tidak ada. Tidak akan pernah di-replay. |
| `skipped` | Pelanggan lama kembali dalam 30 hari; tidak dibuat lead baru. | Tidak ada. |
| `ignored` | Webhook bukan event lead. | Tidak ada. |

---

## 5. Strategi menghadapi CRM yang tidak andal (R4)

CRM Client mengklasifikasikan setiap jawaban CRM. Klasifikasi ini yang menentukan apakah aman untuk retry.

| Jawaban CRM | Lead tersimpan di CRM? | Klasifikasi | Tindakan worker |
|---|---|---|---|
| `201 Created` | Ya | `CREATED` | Simpan `lead_id`, selesai. |
| `503` / `500` | Pasti tidak | `RETRY` | Retry dengan backoff `1s, 2s, 4s, 8s…` (± jitter 20%), maks 5 percobaan. |
| `429` + `Retry-After` | Pasti tidak | `RETRY` | Tunggu minimal sesuai `Retry-After`, lalu retry. |
| Connection refused | Pasti tidak (request tidak sampai) | `RETRY` | Retry dengan backoff. |
| `400` / `401` | Tidak | `FATAL` | Langsung ke `dead`. Mengulang request yang sama tidak akan berhasil. |
| **Timeout** | **Tidak diketahui** | `UNCERTAIN` | **Tidak di-retry.** Langsung ke `dead` dengan catatan *"verify before replay"*. |

### Jebakan CRM lambat

CRM AutoSmart **menyimpan lead dulu, baru menjawab** (bisa sampai 10 detik), dan **tidak punya cek duplikat**. Jadi middleware yang "timeout → kirim ulang" akan membuat lead ganda.

Dua lapis pertahanan:

1. **Timeout middleware (15 dtk) lebih panjang dari CRM paling lambat (10 dtk).** Dalam kondisi normal, middleware menunggu sampai 201 datang, jadi timeout tidak terjadi. Ini aman karena Qiscus sudah dijawab sebelumnya.
2. **Kalau tetap timeout**, event ditandai `UNCERTAIN` dan tidak di-retry otomatis. Admin cek CRM berdasarkan `external_ref` (room id, bagian tengah key). Kalau lead sudah ada, tutup dengan `/admin/resolve` + `lead_id`; kalau belum, baru `/admin/replay`.

Event `resolved` yang membawa `lead_id` tetap dihitung sebagai lead milik pelanggan itu, jadi aturan *returning customer* tetap berlaku: kalau pelanggan yang sama kembali dalam 30 hari, tidak dibuat lead baru.

Trade-off: lebih baik satu lead perlu dicek manusia daripada sales menelepon pelanggan yang sama dua kali.

### Retry tahan restart

Waktu retry berikutnya (`next_attempt_at`) disimpan di Event Store. Saat middleware di-restart, `worker.start()` menjadwalkan ulang semua event `pending`. Jadi crash di tengah retry tidak menghilangkan lead.

---

## 6. Mencegah duplikat (R3)

Duplikat bisa datang dari tiga arah, dan masing-masing ditangani berbeda:

| Sumber duplikat | Penanganan |
|---|---|
| **Qiscus mengirim webhook yang sama lebih dari sekali** (redelivery, retry Qiscus) | **Idempotency key** `qiscus:<room_id>:<message_id>`. Key yang sudah ada dijawab `200 duplicate`. Pengecekan dan penyimpanan terjadi di bawah satu lock, jadi 5 webhook paralel tetap menghasilkan 1 lead. Key disimpan di disk, jadi tetap berlaku setelah restart. |
| **Middleware retry setelah timeout** | Tidak di-retry (lihat bagian 5). |
| **Pelanggan yang sama memulai sesi baru** (room baru, key baru) | **Aturan returning customer**: kalau `customer_key` (`phone:+E164`, atau `<source>:<platform id>` untuk non-WA) punya lead aktif kurang dari 30 hari, event jadi `skipped` dan merujuk lead lama. Setelah 30 hari, lead baru dibuat. Jendela waktu bisa diatur lewat `RETURNING_CUSTOMER_WINDOW_DAYS`. |

---

## 7. Mock CRM

Mock CRM dibuat supaya semua perilaku buruk di Appendix B bisa **direproduksi dengan sengaja**, sehingga ketahanan middleware bisa dibuktikan.

| File | Isi |
|---|---|
| `crm/server.py` | API `/api/leads` (POST/GET/DELETE), pemilihan skenario, endpoint `/_mock/scenarios`. |
| `crm/validation.py` | Validasi field sesuai Appendix B (nama wajib, source valid, phone E.164, WA wajib punya phone). |
| `crm/store.py` | Penyimpanan lead. **Sengaja tanpa cek duplikat**, sama seperti CRM aslinya. |
| `crm/view.py` | Halaman HTML `/leads` untuk reviewer, menandai lead dengan nomor telepon yang sama. |

Tiga cara memicu skenario (`normal`, `slow`, `error`, `error_500`, `rate_limit`):

1. **Header per request:** `X-Mock-Scenario: slow`
2. **Antrean skrip:** `POST /_mock/scenarios {"next":["error","rate_limit"]}`, berlaku untuk request-request berikutnya secara berurutan. Ini cara paling mudah menguji middleware, karena middleware tidak mengirim header khusus.
3. **Acak:** probabilitas (0–1) diatur lewat env var `CRM_CHAOS_SLOW`, `CRM_CHAOS_ERROR`, `CRM_CHAOS_RATE_LIMIT` (default 0.10, 0.05, 0.05).

Detail penting: pada skenario `slow`, lead **disimpan sebelum** jeda, persis seperti perilaku CRM asli yang menjadi sumber jebakan duplikat.

---

## 8. Konfigurasi

Semua konfigurasi lewat environment variable, sehingga sama di lokal, Docker, maupun server.

| Variable | Default | Kegunaan |
|---|---|---|
| `CRM_BASE_URL` | `http://127.0.0.1:4000` | Alamat CRM |
| `CRM_API_TOKEN` | `autosmart-dev-token` | Bearer token ke CRM |
| `CRM_TIMEOUT_SECONDS` | `15` | Harus lebih besar dari waktu terlambat CRM |
| `DEFAULT_COUNTRY` | `MY` | Negara untuk nomor lokal berawalan `0` |
| `MAX_ATTEMPTS` | `5` | Batas percobaan sebelum `dead` |
| `BACKOFF_BASE_SECONDS` / `BACKOFF_MAX_SECONDS` | `1` / `60` | Kurva backoff |
| `RETURNING_CUSTOMER_WINDOW_DAYS` | `30` | Jendela aturan returning customer |
| `WEBHOOK_SECRET` | kosong | Jika diisi, webhook wajib membawa secret ini |
| `MW_DATA_FILE` | `data/middleware_events.json` | Lokasi Event Store |

---

## 9. Keputusan desain dan trade-off

| Keputusan | Alasan | Konsekuensi |
|---|---|---|
| **Terima dulu (202), kirim belakangan** | Qiscus hanya menunggu ±5 dtk, CRM bisa 10 dtk. | Butuh penyimpanan tahan restart dan proses background. |
| **Event Store berupa file JSON** | Tanpa dependency, mudah dibaca reviewer, tahan restart, ditulis atomik (`tmp` + `os.replace`). | Hanya untuk satu proses; seluruh file ditulis ulang setiap perubahan. |
| **Satu worker thread** | Sederhana, urutan terjaga, tidak membanjiri CRM yang sudah punya rate limit. | Throughput terbatas, cukup untuk volume lead dealer. |
| **Timeout tidak di-retry** | CRM tanpa dedupe + lead tersimpan walau lambat = retry membuat duplikat. | Kadang butuh verifikasi manual. |
| **Phone tidak pernah ditebak** | Nomor salah di CRM lebih buruk daripada lead yang dicek manusia. | Ada antrean `needs_review` yang harus dipantau. |
| **Idempotency key dari room + message id** | Stabil di setiap redelivery dari Qiscus. Ada fallback hash body kalau id tidak tersedia. | Asumsi: Qiscus mengirim id yang sama saat redelivery. |

---

## 10. Arah ke produksi

Arsitektur ini sengaja dibuat sederhana untuk assessment. Untuk produksi, bentuknya tetap sama, hanya komponennya diganti dengan versi yang bisa di-scale:

```mermaid
flowchart LR
    Q["Qiscus"] -- webhook --> LB["Load Balancer"] --> API1["Middleware API<br/>(beberapa instance)"]
    API1 -- "INSERT ... ON CONFLICT<br/>(unique key)" --> DB[("Postgres<br/>events + customers")]
    API1 -- enqueue --> MQ[["Queue<br/>Redis / SQS"]]
    MQ --> WK["Worker<br/>(beberapa instance)"]
    WK --> CRM["AutoSmart CRM"]
    WK --> DB
    MQ -. gagal permanen .-> DLQ[["Dead-letter queue"]]
    DLQ --> AL["Alert<br/>Slack / email"]
    DB --> DASH["Dashboard admin<br/>review, replay, resolve"]
```

| Sekarang | Produksi |
|---|---|
| File JSON + lock | Postgres dengan unique index pada idempotency key |
| Heap di memori + thread | Message queue (Redis/SQS) dengan beberapa worker |
| Dead-letter dibaca lewat `/admin/events` | Dead-letter queue + alert otomatis ke tim |
| `/admin/*` tanpa auth | Admin API dengan autentikasi + dashboard |
| Log ke stdout | Log terstruktur + metrik (jumlah `dead`, latensi CRM) |
| Timeout → verifikasi manual | Lookup CRM berdasarkan `external_ref` sebelum retry (jika AutoSmart menyediakan API-nya) |
