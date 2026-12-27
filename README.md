# euthopiar-scraper

خدمة Python (FastAPI + Uvicorn) تكشط وتفهرس إضافات Euthopiar و Nuvio و Stremio وسكربتات JS ومستودعات Aniyomi ومستخرجات الروابط.

تقرأ الخدمة المستودعات المعروفة، وتستخرج منها الروابط المشتقة فقط من المستندات التي تم جلبها فعلاً (لا روابط مُختلقة)، ثم تخزن كل شيء في:

- قاعدة **SQLite** مع بحث **FTS5** (عربي + إنجليزي) في `DATA_DIR/scraper.db`.
- ملف فهرس موحّد **JSON** في `DATA_DIR/index.json` بعد كل فحص.

## ما الذي يُسجَّل؟

لكل مستودع: الرابط، النوع، التصنيف، المصدر الذي اكتشفه، الحالة (`ok` / `failed` / `proxy_required`)، سبب الفشل، رمز HTTP، عدد العناصر، آخر فحص.

لكل عنصر (إضافة/إضافة Nuvio/سكربت JS/إضافة Aniyomi/مستخرج روابط): المعرّف، الاسم، الوصف، الإصدار، المؤلف، الشعار، الأنواع، الكتالوجات، الميتا، مصادر المشاهدة، الموارد، الملف، اللغة، الحالة، والبيانات الخام.

أنواع العناصر (`kind`):

| النوع | المعنى |
|---|---|
| `stremio` | إضافة Stremio / Nuvio بصيغة `manifest.json` |
| `js_scraper` | سكربت JS من مستودع Nuvio/Euthopiar (`manifest.json` فيه `scrapers`) |
| `aniyomi` | إضافة Aniyomi من `index.min.json` (مع مصادرها `sources`) |
| `extractor` | سكربت مستخرج روابط (اسمه أو مساره يحتوي extractor) |

## نقاط النهاية (Endpoints)

| الطريقة | المسار | الوظيفة |
|---|---|---|
| GET | `/health` | حالة الخدمة وقاعدة البيانات |
| GET | `/stats` | إحصائيات شاملة (مستودعات، عناصر حسب النوع والحالة، كتالوجات، مصادر مشاهدة، آخر فحص) |
| GET | `/addons` | قائمة العناصر مع فلاتر: `kind`, `status`, `repo`, `q`, `limit`, `offset` |
| GET | `/addons/{id}` | تفاصيل عنصر بالمعرّف الداخلي أو بمعرّف الإضافة (`addon_id`) |
| GET | `/search?q=...` | بحث FTS5 مع فلاتر `kind`, `status`, وترقيم صفحات |
| POST | `/scan` | بدء فحص جديد (body اختياري: `{"force": false, "include_discovery": true}`) |
| GET | `/scan/status` | حالة الفحص الحالي/الأخير والتقدم (`scan_id` اختياري) |
| GET | `/repos` | قائمة المستودعات وحالتها |
| GET | `/export` | الفهرس الكامل JSON |

## التشغيل المحلي

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# تشغيل الاختبارات
pytest

# تشغيل الخدمة
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

ثم:

```bash
curl http://localhost:8000/health
curl -X POST http://localhost:8000/scan -H 'Content-Type: application/json' -d '{}'
curl http://localhost:8000/scan/status
curl "http://localhost:8000/search?q=anime&limit=10"
curl "http://localhost:8000/addons?kind=aniyomi&limit=10"
```

## متغيرات البيئة

| المتغير | الافتراضي | المعنى |
|---|---|---|
| `DATA_DIR` | `./data` | مجلد قاعدة البيانات والفهرس JSON |
| `SCAN_CONCURRENCY` | `20` | التوازي (من 1 إلى 50) |
| `CACHE_TTL_SECONDS` | `21600` | عمر الكاش (6 ساعات) |
| `REQUEST_TIMEOUT_SECONDS` | `20` | مهلة الطلب |
| `MAX_RETRIES` | `3` | عدد إعادات المحاولة |
| `BACKOFF_BASE_SECONDS` | `1.0` | أساس التراجع الأسي مع jitter |
| `CURL_IMPERSONATE` | `chrome` | بصمة المتصفح في `curl_cffi` |
| `SCRAPER_PROXY` | فارغ | بروكسي اختياري (http/https) للمواقع المحجوبة |
| `ENABLE_BROWSER_FALLBACK` | `0` | تفعيل متصفح Playwright كخيار أخير (يتطلب تثبيت playwright) |
| `SCAN_INTERVAL_SECONDS` | `21600` | فترة الفحص الدوري بالخلفية |
| `BACKGROUND_SCAN_ENABLED` | `1` | تشغيل الفحص الدوري |
| `AUTO_SCAN_ON_START` | `1` | بدء فحص عند إقلاع الخدمة |
| `DISCOVERY_ENABLED` | `1` | مزامنة المستودعات الجديدة من الأدلة |
| `MAX_DISCOVERED_REPOS` | `3000` | حد المستودعات المكتشفة |
| `SOURCES_PATH` | `app/data/sources.json` | ملف بذور المستودعات |

## استراتيجية الكشط

1. **الكاش أولاً**: إن وُجد رد ناجح حديث في `http_cache` لا يُطلب الموقع مرة أخرى. عند انتهاء صلاحية الكاش يُستخدم `ETag` / `Last-Modified` (طلب شرطي).
2. **curl_cffi ببصمة Chrome**: هو المحاولة الأولى دائماً.
3. **إعادة المحاولة مع backoff**: للأخطاء الشبكية و 5xx و 429 و 403 مع تأخير أسي عشوائي.
4. **كشف الحجب**: صفحات Cloudflare / captcha / "Just a moment" تُفحص بـ `selectolax` وتُسجَّل الحالة `proxy_required` مع سبب واضح.
5. **متصفح متخفي اختياري**: `ENABLE_BROWSER_FALLBACK=1` مع تثبيت Playwright، ولا يُستخدم إلا عند الحاجة.
6. **تحليل HTML**: كل استخراج الروابط من الصفحات يتم عبر `selectolax`.
7. **لا روابط وهمية**: الروابط المشتقة تأتي فقط من ملفات CSV/HTML/README/JSON التي تم جلبها فعلاً.

## النشر

- **Docker**: `docker build -t euthopiar-scraper . && docker run -p 8000:8000 -v scraper-data:/data euthopiar-scraper`
- **Render**: استخدم `render.yaml` أو إعدادات الخدمة:
  - Build: `pip install -r requirements.txt`
  - Start: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
  - Region: `oregon`، Plan: `free`، Health check: `/health`

ملاحظة: القرص في خطة Render المجانية مؤقت؛ تُفقد قاعدة البيانات عند إعادة النشر، وتُعاد تعبئتها تلقائياً بفحص عند الإقلاع (`AUTO_SCAN_ON_START=1`).

## ملاحظات

- بذور المستودعات في `app/data/sources.json`، وتشمل مستودعات JS/Nuvio، وفهارس Aniyomi، وإضافات Stremio المعروفة، وأدلة لاكتشاف مستودعات جديدة.
- الفحص الأول يستغرق عدة دقائق حسب الشبكة؛ راقب التقدم من `/scan/status`.
- المشروع للفهرسة والبحث فقط، ولا يستضيف أي محتوى.
