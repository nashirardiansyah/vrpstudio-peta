# Peta jalan bawaan VRP Studio

Repositori ini membangun file **peta jalan** per pulau di Indonesia untuk VRP Studio (add-on "Peta jalan bawaan"):
jaringan jalan yang bisa dilalui mobil dari OpenStreetMap, disimpan ringkas (.npz), sehingga VRP Studio bisa menghitung
jarak dan waktu tempuh jalan **offline** tanpa Docker atau server. File juga menyimpan waktu tempuh
**truk** (`tt`; 0 = jalan terlarang untuk truk 4 m · 2,5 m · 12 m · 16 t), dipakai VRP Studio 0.44+ untuk profil truk.

- `bangun_peta.py`: mengunduh data pulau dari Geofabrik lalu membangun `vrp_peta_<pulau>_<tanggal>.npz` + `peta.json`.
- `.github/workflows/bangun-peta.yml`: menjalankannya otomatis setiap 3 bulan dan menerbitkan hasilnya sebagai rilis.

## Menghubungkan ke VRP Studio
Di portal lisensi (Paket & pengaturan › Rekening & teks), isi kunci **UrlDaftarPeta** dengan:

    https://github.com/<akun>/vrpstudio-peta/releases/latest/download/peta.json

Server lisensi (Lisensi.gs 1.4+) memasukkan daftar ini, lengkap dengan SHA-256 tiap file, ke daftar pembaruan yang
ditandatangani. VRP Studio 0.43+ menawarkan unduhan peta saat dibutuhkan dan memberi tahu bila ada peta yang lebih baru.

## Menjalankan sendiri
    pip install osmium numpy scipy
    python bangun_peta.py java            # atau: semua

## Lisensi data
Data peta © kontributor OpenStreetMap, tersedia di bawah Open Database License (ODbL).

## Pulau dan kapal penyeberangan

Setiap wilayah menyimpan semua jaringan jalan yang cukup besar (≥ 100 simpang), bukan hanya yang terbesar, sehingga
misalnya Bali, Lombok, Sumbawa, Flores, Sumba, dan Timor semuanya ada di peta *Bali & Nusa Tenggara*. Lintasan kapal
penyeberangan OpenStreetMap (`route=ferry`, kecuali `motor_vehicle=no`) ikut sebagai jalan: waktunya dari tag `duration`
bila ada (atau 15 km/jam) ditambah 30 menit antre/naik kapal; truk ikut kecuali `hgv=no`. Pulau yang tidak terhubung
kapal di OSM dilaporkan aplikasi sebagai tidak terjangkau.
