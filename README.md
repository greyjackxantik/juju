# YouTube Live Streaming (Streamlit + FFmpeg)

Aplikasi Streamlit untuk melakukan live streaming ke YouTube (atau server RTMP lain) menggunakan **FFmpeg** dengan dukungan **Seamless Loop (bebas jeda)** dan dua mode:
1. **5 Video Playlist** — Memutar 1 hingga 5 video secara berurutan (bisa dari upload perangkat, link langsung, atau Google Drive).
2. **Video + MP3** — Memutar 1 video background secara loop tanpa jeda dengan playlist hingga 5 file MP3.

### Fitur Seamless Loop
- **Seamless Maksimal (Pre-render TS + Transisi Halus)**: Menormalkan video/audio sekali ke format **MPEG-TS** (`24 fps`, resolusi & audio seragam) dengan opsi **Transisi Crossfade** (akhir video melebur halus ke awal video dan antar-klip), lalu melakukan streaming dengan `-c copy` sehingga CPU tetap sangat ringan dan bebas jeda.
- **Seamless Cepat**: Langsung memulai streaming tanpa pre-render (cocok untuk video berdurasi sangat panjang) dengan sinkronisasi timestamp kontinu.

## Struktur File
- `app.py` — Script utama aplikasi Streamlit.
- `requirements.txt` — Dependensi Python (`streamlit`, `gdown`).
- `packages.txt` — Dependensi sistem untuk Streamlit Cloud (`ffmpeg`).
- `.streamlit/config.toml` — Konfigurasi batas upload maksimal 600 MB.
- `.gitignore` — Mencegah folder sementara `uploads/` ikut terunggah ke GitHub.

## Cara Upload ke GitHub & Jalankan di Streamlit Cloud

1. **Upload ke GitHub**
   Buat repository baru di GitHub, lalu push seluruh isi folder ini:
   ```bash
   git init
   git add .
   git commit -m "Initial commit: Streamlit YouTube Live Streaming"
   git branch -M main
   git remote add origin https://github.com/<username>/<nama-repo>.git
   git push -u origin main
   ```

2. **Deploy di Streamlit Community Cloud**
   - Buka [share.streamlit.io](https://share.streamlit.io) dan login dengan akun GitHub Anda.
   - Klik **Create app** / **New app**.
   - Pilih repository GitHub Anda, branch `main`, dan **Main file path**: `app.py`.
   - Klik **Deploy**. Streamlit akan otomatis memasang `ffmpeg` dari `packages.txt` dan library Python dari `requirements.txt`.

3. **Menjalankan Secara Lokal (Opsional)**
   Pastikan `ffmpeg` sudah terpasang di sistem Anda, lalu jalankan:
   ```bash
   pip install -r requirements.txt
   streamlit run app.py
   ```
