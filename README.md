# euthopiar-scraper

خدمة Python (FastAPI + Uvicorn) لمشروع Euthopiar: فهرس موحّد لكل الإضافات (Stremio/Nuvio/JS/Aniyomi) مع تصنيف إلزامي، ومصادر إنتاج للمحتوى (Anikoto و AnimeGG و أكوام)، ومحلّل روابط بسلسلة بدائل.

## القرارات المعتمدة

| القرار | التنفيذ |
|---|---|
| Turso مصدر الحقيقة | عند وجود `TURSO_URL` و `TURSO_TOKEN`: يُستخدم Turso للمزامنة والاستيراد عند الإقلاع. وإلا SQLite محلي فقط. SQLite المحلي كاش يُبنى من اللقطة `app/data/snapshot.json.gz` عند الإقلاع. |
| لا متصفح متخفي | الجلب كله عبر `curl_cffi` ببصمة Chrome. لا Playwright ولا متصفح. |
| الصور من Cloudflare Worker | الروابط تُوقَّع بـ HMAC-SHA256 (`IMAGE_WORKER_URL` + `IMAGE_SIGNING_SECRET`). Render لا يقدّم صورًا. كود الـ Worker في `cloudflare/image-worker.js`. |
| الجدولة عبر GitHub Actions | `.github/workflows/schedule.yml` يشغّل `scripts/sync_job.py` كل 6 ساعات. كرون السيرفر معطّل افتراضيًا (`BACKGROUND_SCAN_ENABLED=0`, `AUTO_SCAN_ON_START=0`). |
| المشغّل | استجابة `/resolve` تعيد `player`: `media3` لكل الروابط المباشرة (`hls/mp4/dash/webm/direct`) و `webview` فقط لـ `embed` و `youtube`. |
| الأسرار على السيرفر فقط | `DEEPSEEK_API_KEY` و `ADMIN_API_KEY` و `TURSO_TOKEN` من متغيرات البيئة. لا تُقبل مفاتيح من العميل. أي مفتاح ناقص يعطّل نقطته فقط ولا يمنع الإقلاع. |
| التصنيف الإلزامي | كل عنصر في الفهرس يحمل `classification` = `js` / `kotlin` / `extractor` / `dead` مع حالة وسبب. |
| تنفيذ الإضافات | JS والمستخرجات تُنفَّذ على السيرفر، و Stremio/Nuvio إضافات HTTP بعيدة، و Aniyomi (Kotlin) تُفهرس وتُصنَّف وتُختبر وتُنفَّذ على الجهاز عبر إطار Euthopiar. |

## التغطية (coverage.json)

تقرير `coverage.json` يغطي كل عناصر الفهرس (1547 عنصرًا) دون أي عنصر «غير معروف»: لكل عنصر تصنيف وحالة وسبب و`execution`. يُبنى عبر:

```bash
python scripts/build_coverage.py --probe --out coverage.json
```

- `--probe` يفحص حياة روابط Stremio وملفات سكربتات JS، فيُنقل العنصر الميت إلى `dead` مع سبب الفشل.
- العناصر التي ينتمي مستودعها إلى حالة `failed` أو `proxy_required` تُصنَّف `dead` تلقائيًا.

## المصادر الإنتاجية (ثلاثة فقط)

| المصدر | المفتاح | الاستخدام على السيرفر |
|---|---|---|
| Anikoto | `anikoto` | `https://anikototv.bz` — بحث عبر `/filter`، تفاصيل، حلقات عبر AJAX مع رمز `vrf`، سيرفرات واستخراج روابط/embed |
| AnimeGG | `animegg` | `https://www.animegg.org` — بحث وتفاصيل وحلقات، واستخراج `videoSources` من صفحة الـ embed |
| أكوام | `akwam` | `https://akwam.ss` — بحث وتفاصيل وحلقات (مسلسلات وأفلام)، واستخراج `source[src]` من صفحة المشاهدة |

اختبار حي لكل مصدر مع نسبة النجاح:

```bash
python scripts/provider_check.py --query one
```

المصدر المحجوب يُسجَّل سببه ولا يوقف المصادر الأخرى.

## عقد الـ API

التوثيق الكامل في `/docs` و `/openapi.json`. النقاط الأساسية:

| الطريقة | المسار | الوظيفة |
|---|---|---|
| GET | `/health` | حالة الخدمة |
| GET | `/stats` | إحصائيات الفهرس والتصنيفات |
| GET | `/home` | أقسام الرئيسية (الأكثر مشاهدة، الأحدث، من الفهرس) مع حالة كل مصدر |
| GET | `/title/{id}` | تفاصيل عنوان + الحلقات (id مثل `anikoto:watch/...`) |
| GET | `/search?q=` | نتائج العنوان من المصادر (`results`) + بحث إضافات الفهرس (`items`/`total`) |
| POST | `/resolve` | حل رابط مشاهدة بسلسلة بدائل + كاش قصير `expires_in` + سجل المحاولات |
| GET | `/subtitles` | مسارات الترجمة الخارجية المتاحة من المصادر |
| GET | `/schedule` | جدول البث (AniList ثم بديل من المصادر) |
| POST | `/assistant/chat` | مساعد DeepSeek (يتطلب `DEEPSEEK_API_KEY`) |
| POST | `/scan` / GET `/scan/status` | فحص الفهرس ومتابعة تقدمه |
| GET | `/addons`, `/addons/{id}`, `/repos`, `/export` | الفهرس الكامل (JSON) |
| POST | `/admin/jobs/sync` | بدء مزامنة (يتطلب `X-Admin-Key` أو Bearer) |
| GET | `/admin/jobs/health` | صحة المهام والمكوّنات (يتطلب المفتاح الإداري) |

مثال:

```bash
curl -X POST http://localhost:8000/resolve -H 'Content-Type: application/json' \
  -d '{"source":"anikoto","title":"One Piece","season":1,"episode":1}'
```

## تطبيع المواسم والحلقات

`app/normalize.py` يوحّد العناوين العربية (الهمزات، التاء المربوطة، التشكيل، الأرقام العربية) ويستخرج `(season, episode)` من أنماط مثل `S02E05` و `1x02` و `Season 2 Episode 5` و `الموسم الثاني الحلقة 12` و `/ep-18`، ويعيد تسمية موحّدة مثل `S01E01`.

## محلّل الروابط (Resolver)

- يقبل `m3u8` و `mp4` و `dash` و `webm` و `embed` و `YouTube` وأي رابط مباشر.
- ترتيب السلسلة: المصدر المطلوب (الأفضل جودة أولًا) ← جودة أقل من نفس المصدر ← مصدر آخر ← embed/YouTube.
- كل فشل يُسجَّل في `attempts` وفي جدول `resolve_log` في SQLite.
- كاش قصير العمر (`RESOLVER_TTL_SECONDS`، افتراضي 600 ثانية) ولا تُخزَّن روابط دائمة ولا فيديو ولا ملفات ترجمة كاملة.

## متغيرات البيئة الجديدة

| المتغير | الافتراضي | المعنى |
|---|---|---|
| `ADMIN_API_KEY` | فارغ | مفتاح نقاط `/admin/*`؛ غيابه يعطّل النقاط فقط |
| `DEEPSEEK_API_KEY` | فارغ | مفتاح مساعد `/assistant/chat` |
| `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | `https://api.deepseek.com` / `deepseek-chat` | إعدادات المزود |
| `TURSO_URL` / `TURSO_TOKEN` | فارغ | تفعيل Turso |
| `IMAGE_WORKER_URL` / `IMAGE_SIGNING_SECRET` | فارغ | توقيع روابط الصور عبر Cloudflare Worker |
| `RESOLVER_TTL_SECONDS` | `600` | عمر كاش الروابط |
| `PROVIDERS_ENABLED` | `1` | تفعيل المصادر الثلاثة |
| `PROVIDER_TIMEOUT_SECONDS` | `15` | مهلة طلب المصدر |
| `SCHEDULE_TTL_SECONDS` | `3600` | عمر كاش جدول البث |
| `BACKGROUND_SCAN_ENABLED` | `0` | كرون السيرفر (معطّل افتراضيًا) |
| `AUTO_SCAN_ON_START` | `0` | فحص عند الإقلاع (معطّل افتراضيًا) |

## التشغيل والاختبارات

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

- `tests/` يغطي: المحللات، القاعدة وFTS، الفحص، التصنيف والتغطية، تطبيع المواسم، المحلّل، المصادر الثلاثة (بيانات ثابتة)، عقد الـ API، الإدارة، الصور، Turso، واللقطة.
- الاختبار الحي للمصادر اختياري: `LIVE_TESTS=1 pytest tests/test_providers.py` أو `python scripts/provider_check.py`.

## النشر

- **Render**: `render.yaml` جاهز (المنطقة oregon، خطة free، لا كرون ولا متصفح). أضف الأسرار من لوحة Render عند الحاجة.
- **GitHub Actions**: `.github/workflows/schedule.yml` يحتاج اختياريًا أسرار `TURSO_URL`, `TURSO_TOKEN`, `RENDER_SERVICE_URL`, `ADMIN_API_KEY`.
- **Cloudflare Worker**: `cd cloudflare && wrangler deploy image-worker.js --name euthopiar-images` ثم اضبط `IMAGE_SIGNING_SECRET` و `ALLOWED_HOSTS`، وضع نفس القيمة في `IMAGE_SIGNING_SECRET` على السيرفر مع `IMAGE_WORKER_URL`.
- **Docker**: `docker build -t euthopiar-scraper . && docker run -p 8000:8000 -v scraper-data:/data euthopiar-scraper`

ملاحظة: قرص Render المجاني مؤقت؛ الفهرس يُبنى عند الإقلاع من اللقطة الموجودة في المستودع، و Turso يحفظ المصدر الحقيقي عند تفعيله. المشروع للفهرسة والبحث فقط ولا يستضيف أي محتوى.
