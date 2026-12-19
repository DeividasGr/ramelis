# Ramelis

Pasidaryk pats skaitmeninis nuotraukų rėmelis su Raspberry Pi. Nuotraukos rodomos per visą
HDMI ekraną su švelniu perėjimu, o valdomos iš telefono naršyklės namų Wi-Fi tinkle:
įkelti, ištrinti, kita nuotrauka, ekranas įj./išj., keitimo intervalas ir maišymas.

Darbalaukio nereikia: programa piešia tiesiai į ekraną per Linux framebuffer (`/dev/fb0`,
tą patį kelią, kuriuo rodoma konsolė), o kadrus paruošia pygame. Pasirinktinai galima naudoti
SDL2 KMS/DRM (`RAMELIS_OUTPUT=kms`). Paleidžiama automatiškai įsijungus Pi (systemd paslauga).

## Aparatūra

- Raspberry Pi 3 Model B (1 GB RAM, Wi-Fi 2,4 GHz)
- microSD kortelė su Raspberry Pi OS Lite 64-bit (Debian 13 „trixie“), KMS tvarkyklė `vc4-kms-v3d`
- 7" HDMI IPS ekranas, 1024x600 (jutiklio nereikia)
- Maitinimo blokas Pi ir ekranui

## Kaip tai veikia

- `app.py`: visa programa. Pagrindinėje gijoje sukasi skaidrių peržiūra (pygame), foninėje gijoje
  veikia valdymo puslapis (Flask, 8080 prievadas). Bendra būsena saugoma po užraktu.
- Įkeliant nuotrauka apdorojama (Pillow): pritaikoma EXIF orientacija, nuotrauka be apkarpymo
  sutalpinama į 1024x600, tuščia vieta užpildoma sulieta ir patamsinta tos pačios nuotraukos
  kopija, išsaugoma JPEG; dar sukuriama kvadratinė miniatiūra. Ne paveikslėliai atmetami.
- Duomenys laikomi `data/` aplanke (jis nepatenka į git): `data/photos`, `data/thumbs`,
  `data/settings.json`. Jie išlieka po perkrovimo ir po `./update.sh`.
- `ramelis.service`: systemd paslauga (`Restart=always`), `install.sh` ją įdiegia.

## Pirmas įdiegimas Pi

Prisijunkite prie Pi per SSH (iš Windows PowerShell):

```powershell
ssh deividas@192.168.1.203
```

Tada Pi:

```bash
sudo apt-get update && sudo apt-get install -y git   # Lite versijoje git gali nebūti
git clone https://github.com/<jusu-vardas>/ramelis.git ~/ramelis
cd ~/ramelis
./install.sh
```

`install.sh` įdiegia paketus (`python3-pygame`, `python3-flask`, `python3-pil` ir KMS bibliotekas),
sukuria `data/` aplankus, įtraukia vartotoją į `video` ir `render` grupes, įdiegia ir paleidžia
`ramelis` paslaugą. Pabaigoje parodo valdymo puslapio adresą. Skriptą galima leisti kiek norite
kartų, ir jis veikia, kad ir kur klonuotumėte repozitoriją (paslauga sukonfigūruojama tam aplankui).

Telefone (tame pačiame Wi-Fi) atidarykite **http://192.168.1.203:8080**. Kol nuotraukų nėra,
ekrane rodomas šis adresas.

## Atnaujinimas

Kompiuteryje: `git push`. Tada Pi:

```bash
cd ~/ramelis && ./update.sh
```

`update.sh` atlieka `git pull`, atnaujina systemd paslaugą, jei ji pasikeitė, ir perkrauna programą.
Nuotraukos ir nustatymai lieka.

## Žurnalai ir valdymas

```bash
journalctl -u ramelis -f          # žurnalas realiu laiku
journalctl -u ramelis -b          # visas žurnalas nuo įjungimo
systemctl status ramelis
sudo systemctl restart ramelis
sudo systemctl stop ramelis       # sustabdyti (pvz., derinant rankiniu būdu)
```

## Kūrimas ir bandymas Windows kompiuteryje

Kompiuteryje galima naudoti pip (Pi to nereikia):

```powershell
py -m pip install pygame flask pillow
py app.py --windowed
```

Atsidaro 1024x600 langas (Windows sistemoje `--windowed` įjungtas visada), o valdymo
puslapis veikia adresu http://localhost:8080. Klavišai: rodyklė dešinėn arba tarpas = kita
nuotrauka, `Esc`/`Q` = išeiti. Bandymų duomenys saugomi tame pačiame `data/` aplanke; kitą
aplanką galima nurodyti su `--data C:\kelias`.
Linux sistemoje langų režimą įjungia `--windowed` arba `RAMELIS_WINDOWED=1`.

Testai (ekrano nereikia):

```powershell
py -m unittest discover -s tests -v
```

Kiti parametrai: `py app.py --help` (`--port`, `--host`, `--data`).

## Saugumas

Valdymo puslapis **neturi slaptažodžio**: jį gali naudoti bet kas jūsų namų tinkle. Tai tinka
namų Wi-Fi tinklui, bet neperadresuokite 8080 prievado maršrutizatoriuje į internetą.

## Ekrano išjungimas ir naktinis režimas

Valdymo puslapio skiltyje **Naktinis režimas**:

- **Išjungti ekraną naktį**, **nuo** / **iki** (pvz., 22:00–06:00): ekranas pats išsijungia ir
  ryte vėl įsijungia. Jei naktį paspausite „Ekranas“, jis įsijungs iki ryto, o kitą naktį
  vėl išsijungs. Dieną rankiniu būdu išjungtas ekranas lieka išjungtas (ir po perkrovimo).
  Laikas imamas iš Pi laikrodžio: puslapyje matosi „Rėmelio laikas dabar“. Jei jis neteisingas,
  nustatykite laiko juostą: `sudo timedatectl set-timezone Europe/Vilnius`.
- **Išjungimo būdas**:
  - **Juodas ekranas**: rodomas juodas vaizdas, bet ekrano apšvietimas dega
    (jį išjungia tik fizinis jungiklis ant ekrano).
  - **Atjungti USB maitinimą**: su [`uhubctl`](https://github.com/mvp/uhubctl) išjungiamas
    Pi USB lizdų maitinimas. Jei ekranas maitinamas iš Pi USB lizdo, jis užgęsta visiškai, kartu
    su apšvietimu. Įjungus maitinimas grąžinamas ir vaizdas po kelių sekundžių atsiranda vėl.
    Pi 3B visi 4 USB lizdai išjungiami kartu (Wi-Fi ir Ethernet lieka veikti), tad tuo metu
    neveiks ir kiti USB įrenginiai. Jei ekranas maitinamas atskiru adapteriu, šis būdas
    apšvietimo neišjungs.

Naudojant USB būdą, būtinai nustatykite raišką `cmdline.txt` faile (žr. „Trikčių šalinimas“ →
„Vaizdas ištemptas“), kitaip po įjungimo vaizdas gali būti ištemptas.

`./install.sh` įdiegia `uhubctl` ir leidžia paslaugai paleisti būtent šią vieną komandą per
`sudo` be slaptažodžio (`/etc/sudoers.d/ramelis-uhubctl`). Išbandyti rankiniu būdu:

```bash
sudo uhubctl                       # parodo USB šakotuvus ir prievadus
sudo uhubctl -l 1-1 -p 2 -a off    # išjungti USB maitinimą (Pi 3B)
sudo uhubctl -l 1-1 -p 2 -a on     # įjungti
```

Kitam Pi modeliui ar šakotuvui argumentus galima pakeisti: `sudo systemctl edit ramelis`,

```ini
[Service]
Environment="RAMELIS_UHUBCTL_ARGS=-l 1-1 -p 2"
```

## Fiksuotas IP adresas

Kad adresas nesikeistų, maršrutizatoriuje nustatykite DHCP rezervaciją (angl. *DHCP reservation*
arba *static lease*): Pi MAC adresui priskirkite 192.168.1.203. MAC adresą Pi parodo
`ip link show wlan0`. Jei jūsų telefonas palaiko mDNS, dažnai veikia ir adresas
http://ramelis.local:8080.

## Trikčių šalinimas

**Ekrano išvestis.** Žurnale (`journalctl -u ramelis -b | grep Display`) matosi, kuri naudojama:
`output framebuffer` (numatytoji, `/dev/fb0`) arba `output SDL KMSDRM`. Ant Pi 3 su `vc4` SDL
KMS/DRM rodė tik juodą ekraną (o be Mesa EGL bibliotekų lūždavo su `EGL not initialized`),
todėl numatytoji yra framebuffer. Norint išbandyti KMS: `sudo systemctl edit ramelis`, įrašykite

```ini
[Service]
Environment=RAMELIS_OUTPUT=kms
```

ir `sudo systemctl restart ramelis`. Šis nustatymas išlieka ir po `./update.sh`; grąžinti:
`sudo systemctl revert ramelis`. Po KMS bandymo **perkraukite Pi** (`sudo reboot`): SDL išeidamas
gali palikti HDMI išvestį juodą, kol sistema nepaleidžiama iš naujo.

**Juodas ekranas** (`journalctl -u ramelis -b`):
- `/boot/firmware/config.txt` turi būti eilutė `dtoverlay=vc4-kms-v3d`.
- Ar ekranas aptiktas: `cat /sys/class/drm/card*-HDMI-A-1/status` turi rodyti `connected`.
  Įjunkite ekraną prieš Pi arba perkraukite Pi su įjungtu ekranu.
- Ar vartotojas turi teises: `groups deividas` turi rodyti `video`, `render` ir `tty`
  (`./install.sh` jas prideda), `ls -l /dev/dri`.
- Ar ne pats ekranas išjungtas: patikrinkite mygtuką „Ekranas“ valdymo puslapyje.
- Bandykite rankiniu būdu: `sudo systemctl stop ramelis && python3 app.py`, klaidos matysis iškart.

**Vaizdas ištemptas ar pasislinkęs, ypač po ekrano išjungimo per USB**: kai ekranas vėl gauna
maitinimą, Pi jį aptinka iš naujo. Jei ekranas dar nespėjo atsakyti, Pi parenka atsarginę raišką
(pvz., 1024x768), o 1024x600 vaizdas ištempiamas. Sprendimas: priverstinai nustatyti raišką.
Ši eilutė pridedama `/boot/firmware/cmdline.txt` gale (failas turi likti **viena eilutė**):

```bash
sudo cp /boot/firmware/cmdline.txt /boot/firmware/cmdline.txt.bak
grep -q "video=HDMI-A-1" /boot/firmware/cmdline.txt || sudo sed -i '1 s/$/ video=HDMI-A-1:1024x600@60/' /boot/firmware/cmdline.txt
cat /boot/firmware/cmdline.txt   # patikrinkite, ar viena eilutė
sudo reboot
```

Tą patį padeda ir tada, kai žurnale matosi `Screen is not 1024x600`.

**Matosi konsolės tekstas, mirksi žymeklis arba vaizdas trūkčioja perkraunant**: tty1 konsolė
(prisijungimo raginimas) gali trukdyti. Išjunkite ją:

```bash
sudo systemctl disable --now getty@tty1
```

Mirksintį žymeklį dar galima paslėpti `/boot/firmware/cmdline.txt` pridėjus ` vt.global_cursor_default=0`.
Prisijungti per SSH tai netrukdo.

**Valdymo puslapis neatsidaro**:
- Ar telefonas tame pačiame Wi-Fi (ne svečių tinkle, kuris dažnai izoliuoja įrenginius)?
- Pi adresas: `hostname -I`. Ar programa klausosi: `ss -tlnp | grep 8080`.
- `systemctl status ramelis`: jei paslauga vis persikrauna, priežastis bus žurnale.

**Nepavyksta įkelti nuotraukos**: palaikomi JPEG, PNG, WebP, GIF, BMP ir kt. iPhone HEIC
nuotraukas Safari įkeldamas paprastai pats paverčia JPEG; jei ne, nustatykite
*Settings → Camera → Formats → Most Compatible*.

## Failai

- `app.py`: programa (ekranas, valdymo puslapis, nuotraukų apdorojimas)
- `ramelis.service`: systemd paslaugos šablonas
- `install.sh`: pirmas įdiegimas Pi (galima kartoti)
- `update.sh`: atnaujinimas Pi (`git pull` ir perkrovimas)
- `tests/`: automatiniai testai
- `data/`: nuotraukos, miniatiūros ir nustatymai (ne git)
