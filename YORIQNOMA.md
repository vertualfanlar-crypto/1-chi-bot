# Reklama to'lov boti — oddiy yo'riqnoma

## Bot nima qiladi
Bu bot guruhlarda reklamani pullik qiladi. **Istalgan odam** botni o'z guruhiga qo'shib, **o'z kartasini** ulay oladi. Pul har bir guruh egasining o'z kartasiga tushadi.

**Guruh egasi uchun:**
1. Botga kirib «➕ Botni o'z guruhimga qo'shish» tugmasini bosadi va guruhni tanlaydi.
2. Botni guruhda **admin** qiladi ("Xabarlarni o'chirish" huquqi bilan).
3. Botga `/panel` yozadi (yoki guruhdagi «⚙️ Guruhni sozlash» tugmasini bosadi) va quyidagilarni kiritadi:
   - karta raqami va karta egasining ismi;
   - tariflar (boshida o'zi "1 kun — 20 000" va "15 kun — 50 000" turadi, ularni o'zgartirish mumkin).
4. Cheklar va reklamalar unga keladi, u tasdiqlaydi.

**Reklama beruvchi uchun:**
1. Guruhga link tashlasa, bot uni o'chiradi va «💳 Reklama huquqini olish» tugmasini chiqaradi.
2. Tugmani bosib tarif tanlaydi, kartaga pul o'tkazadi va chek rasmini yuboradi.
3. Guruh egasi tasdiqlagach, tanlangan muddat davomida:
   - guruhga o'zi link tashlay oladi, **yoki**
   - botda «📝 Reklama joylash» tugmasini bosib, reklamasini (matn, rasm, video) yuboradi. Guruh egasi «✅ Joylash» ni bossa, bot uni guruhga joylaydi.
4. Obuna tugashiga 1 kun qolganda bot eslatadi.

**Admin panelda nimalar bor:** karta, tariflar (qo'shish/o'chirish), obunachilar ro'yxati, odamga qo'lda kun berish, "Reklamani tekshirish" (✅ bo'lsa avval egasi ko'radi, ❌ bo'lsa reklama darhol joylanadi), guruhni yoqish/o'chirish, statistika.

Qo'shimcha buyruqlar: `/remove USER_ID` — obunani bekor qilish, `/id` — ID raqamni bilish, guruhda `/setup` — guruhni o'ziga biriktirish (bot oldinroq qo'shilgan bo'lsa).

---

## 1-qadam. Token olish (2 daqiqa)
1. Telegramda **@BotFather** ga kiring, `/newbot` yozing.
2. Bot nomini yozing (masalan: `Reklama Yordamchi`).
3. Username yozing, oxiri `bot` bilan tugashi kerak (masalan: `vidipay_reklama_bot`).
4. BotFather uzun **token** beradi — shuni saqlab qo'ying.

## 2-qadam. Sozlash
1. `.env.example` faylidan nusxa olib, nomini **`.env`** qiling.
2. `BOT_TOKEN=` qatoriga tokenni yozing. Boshqa hech narsa majburiy emas: karta va tariflarni har bir guruh egasi botning o'zida kiritadi.

## 3-qadam. Kompyuterda sinab ko'rish
1. Python o'rnating: https://www.python.org/downloads/ (o'rnatishda **"Add Python to PATH"** belgisini qo'ying).
2. Bot papkasida terminal (cmd) oching va yozing:
   ```
   pip install -r requirements.txt
   python bot.py
   ```
3. "Bot ishga tushdi" degan yozuv chiqsa — tayyor. Botga `/start` yozib ko'ring.

## 4-qadam. Sinov
1. Botni test guruhga qo'shing va admin qiling.
2. Botda `/panel` → guruh → «💳 Karta raqami» ni kiriting.
3. Boshqa akkauntdan guruhga `t.me/test` yozing — bot o'chirishi kerak.
4. O'sha akkauntdan to'lov qilib, chek yuboring, so'ng tasdiqlang va «📝 Reklama joylash» ni sinab ko'ring.

## 5-qadam. Render'ga joylash (bepul, 24/7)

### Muhim: 2 ta muammo va ularning yechimi (kodda bor)
1. **Uxlab qolish.** Render bepul tarifda 15 daqiqa so'rov kelmasa, bot "uxlab" qoladi. Yechim: bot har 10 daqiqada o'z manziliga so'rov yuborib turadi (kod ichida, hech narsa qilish shart emas). Zaxira uchun quyidagi **UptimeRobot** ni ham ulang.
2. **Ma'lumotlar o'chib ketishi.** Render bepul tarifda disk doimiy emas: qayta ishga tushganda yoki yangilanganda `bot.db` (kim to'lagan, kartalar, tariflar) **o'chib ketadi**. Yechim: bot bazani har 2 daqiqada (o'zgarish bo'lsa) **super admin**ning Telegramiga fayl qilib yuboradi va pin qiladi. Qayta ishga tushganda o'sha pin qilingan fayldan avtomatik tiklaydi.
   - Shuning uchun super admin (`9269263601`) **botga albatta `/start` bosgan bo'lsin**.
   - Super admin bot bilan chatdagi pin qilingan "🗄 Bot bazasi zaxirasi" faylini **o'chirmasin va pindan olmasin**.
   - Eng ko'pi bilan oxirgi 1–2 daqiqadagi o'zgarish yo'qolishi mumkin.

### A. Kodni GitHub'ga yuklash
1. https://github.com da ro'yxatdan o'ting.
2. **New repository** → nom bering (masalan `reklama-bot`) → **Private** ni tanlang → **Create**.
3. **uploading an existing file** havolasini bosing va shu fayllarni tashlang: `bot.py`, `requirements.txt`, `render.yaml`, `.gitignore`.
4. ⚠️ **`.env` faylini YUKLAMANG** — unda token bor. Token Render'ning o'zida kiritiladi.
5. **Commit changes** ni bosing.

### B. Render'da ishga tushirish
1. https://render.com ga kiring → **GitHub bilan kirish**.
2. **New +** → **Web Service** → GitHub'dagi `reklama-bot` ni tanlang.
3. Sozlamalar:
   - Runtime: **Python 3**
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `python bot.py`
   - Instance Type: **Free**
4. **Environment Variables** bo'limida qo'shing:
   - `BOT_TOKEN` = BotFather bergan token
   - `SUPER_ADMIN_IDS` = `9269263601`
   - `DEFAULT_TARIFFS` = `1:20000,15:50000`
5. **Create Web Service** ni bosing. 2–3 daqiqada Logs'da `Bot ishga tushdi: @...` chiqadi.
6. Yuqorida sizning manzilingiz ko'rinadi, masalan `https://reklama-bot-xxxx.onrender.com`. Uni brauzerda ochsangiz "Bot ishlayapti ✅" chiqadi.

### C. UptimeRobot (zaxira "uyg'otgich", bepul)
1. https://uptimerobot.com da ro'yxatdan o'ting.
2. **Add New Monitor** → turi **HTTP(s)**.
3. URL: `https://reklama-bot-xxxx.onrender.com/health` (o'zingizning manzil).
4. Interval: **5 minutes** → **Create**.

### Eslatmalar
- Render oyiga 750 soat bepul beradi — bitta bot uchun butun oyga yetadi. Boshqa bepul servis qo'shsangiz, soatlar bo'linadi.
- Bot Render'da ishlayotganda uni **kompyuteringizda bir vaqtda ishga tushirmang** — ikkalasi to'qnashadi.
- Kodni o'zgartirsangiz, GitHub'ga yangi `bot.py` ni yuklang — Render o'zi yangilaydi (baza zaxiradan tiklanadi).
- Mijoz ko'payib, bot jiddiy pul ishlay boshlasa, Render'ning pullik tarifiga (oyiga ~7$, doimiy disk bilan) o'tish ishonchliroq.
