# Despliegue en una VM (pasos comunes)

Objetivo: el bot funcionando las 24 h en una VM con Ubuntu 24.04, con reinicio automático.
Primero crea la VM con la guía de tu proveedor: [AZURE.md](AZURE.md) o [ORACLE.md](ORACLE.md). Luego sigue aquí.

Comandos del PC en **PowerShell**; comandos de la VM en **bash** (por SSH). En los ejemplos:
- `<clave>`: la clave privada SSH en tu PC (p. ej. `$HOME\.ssh\gymbot_key.pem`).
- `<usuario>`: el de la VM (`azureuser` en Azure, `ubuntu` en Oracle).
- `<IP>`: la IP pública de la VM.

> **Antes de empezar**
> - **Una sola instancia del bot a la vez.** Si lo tienes encendido en el PC, apágalo: dos bots con el mismo token chocan en Telegram.
> - **Tus credenciales de la USC quedarán en la VM.** Van en un fichero con permisos 600, fuera del repo. Aun así, siguen siendo personales e intransferibles según la normativa TIC de la USC: custódialas.

## 1. Entrar en la VM
```powershell
ssh -i "<clave>" <usuario>@<IP>
```
Comprueba la arquitectura y la memoria:
```bash
uname -m; free -h   # x86_64 o aarch64; las dos valen
```

## 2. Copiar el código (sin secretos)
`git archive` empaqueta **solo lo versionado**: ni `.env`, ni `data/`, ni `debug/`, ni capturas. En el PC:
```powershell
cd <carpeta del repo>
git archive --format=tar.gz -o "$env:TEMP\gymbot.tar.gz" HEAD
scp -i "<clave>" "$env:TEMP\gymbot.tar.gz" <usuario>@<IP>:~
```
En la VM:
```bash
mkdir -p ~/gymbot && tar -xzf ~/gymbot.tar.gz -C ~/gymbot && cd ~/gymbot
sudo bash deploy/vm-setup.sh
exit   # vuelve a entrar para que docker funcione sin sudo
```
`vm-setup.sh` instala Docker y las actualizaciones automáticas de seguridad, crea `/etc/gymbot/env` vacío (permisos 600) y, si la VM tiene menos de 2 GB de RAM, añade 2 GB de swap.

## 3. Secretos
En la VM:
```bash
cd ~/gymbot
docker compose -f deploy/compose.yaml build
UID_BOT=$(docker run --rm gymbot:local id -u)   # usuario del contenedor
sudo nano /etc/gymbot/env
```
Contenido (como `env.example`):
```
GYMBOT_MODE=real
USC_USER=<tu usuario>@rai.usc.es
USC_PASS='<tu contraseña>'
TELEGRAM_TOKEN=<token de @BotFather>
TELEGRAM_CHAT_ID=<tu chat id>
DRY_RUN=0
AUTO_DRY_RUN=1
```
- `DRY_RUN=0` y `AUTO_DRY_RUN=1` es el **escalón 2**: tus órdenes son reales y lo automático va en simulacro.
- Para empezar con todo en simulacro, pon `DRY_RUN=1`.

Después:
```bash
sudo chown "$UID_BOT" /etc/gymbot/env && sudo chmod 600 /etc/gymbot/env
docker compose -f deploy/compose.yaml run --rm gymbot python3 -m gymbot check-config
```
`check-config` debe terminar con «Configuración correcta». No muestra ningún valor.

## 4. Primer login desde la VM (supervisado)
La VM sale a internet con una IP de centro de datos, quizá de otro país. Antes de arrancar el bot, **un solo** login de prueba, contigo delante:
```bash
docker compose -f deploy/compose.yaml run --rm gymbot python3 -m gymbot login-test
```
Si pide captcha o segundo factor, o la USC avisa de un acceso raro: **no sigas**: no arriesgues tu cuenta.

## 5. Arrancar
```bash
docker compose -f deploy/compose.yaml up -d
docker compose -f deploy/compose.yaml logs -f   # Ctrl+C sale del log, no para el bot
```
En los logs, al arrancar, debe salir «Bot en modo REAL…». Después, desde el móvil: `estado` y `reservas`.

## 6. Comprobaciones
- **Sobrevive a un reinicio:** `sudo reboot`, esperar 1–2 min y escribirle al bot. Debe responder sin hacer nada más.
- **Memoria durante una operación real:** mientras hace una reserva o un cambio, en otra sesión SSH:
  ```bash
  docker stats --no-stream; free -h
  ```
  Si la VM se queda sin memoria, sube de tamaño o añade swap.

## Uso diario
| Para | En la VM |
|---|---|
| Ver el log | `docker compose -f deploy/compose.yaml logs -f --tail 100` |
| Parar o arrancar | `docker compose -f deploy/compose.yaml stop` / `start` |
| Actualizar el código | repetir el paso 2 (copiar y descomprimir) y `docker compose -f deploy/compose.yaml up -d --build` |
| Desbloquear el login | `docker compose -f deploy/compose.yaml run --rm -it gymbot python3 -m gymbot unlock` |
| Estado del freno de logins | `docker compose -f deploy/compose.yaml run --rm gymbot python3 -m gymbot login-status` |
| Exportar los datos | `docker compose -f deploy/compose.yaml run --rm gymbot python3 -m gymbot datos` y, para traerlos: `docker cp $(docker compose -f deploy/compose.yaml ps -q gymbot):/data/export ./export` |

## Si algo va mal
- **El bot no arranca:** mira `logs`. Si dice «Configuración incompleta», revisa `/etc/gymbot/env` con `check-config`.
- **«Login bloqueado»:** antes de desbloquear, entra a mano en la web de la USC y comprueba que tu cuenta va bien.
- **Se filtró algo:** el token de Telegram se cambia con `/revoke` en @BotFather; la contraseña de la USC, en la USC. Después actualiza `/etc/gymbot/env` y ejecuta `docker compose -f deploy/compose.yaml up -d`.
