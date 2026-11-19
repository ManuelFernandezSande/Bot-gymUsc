# Crear la VM en Oracle Cloud (Always Free, Ampere A1)

Alternativa a [AZURE.md](AZURE.md). Más memoria (hasta 12 GB gratis), pero **pide tarjeta** al darse de alta.
Cuando la VM esté creada, sigue con [DESPLIEGUE.md](DESPLIEGUE.md) (usuario `ubuntu`).

## 1. Cuenta y región
- Al crear la cuenta, elige **Spain Central (Madrid)** como región de origen si te la ofrece. No se puede cambiar después. Así el login de la USC llega desde una IP española.
- **Instancias inactivas:** Oracle puede recuperar instancias Always Free que considera inactivas, y este bot consume muy poca CPU. Revisa en su documentación actual las condiciones de «idle Always Free compute instances». Hay quien cuenta que pasar la cuenta a *Pay As You Go* lo evita sin coste mientras no salgas de los límites gratuitos; a cambio, la tarjeta queda expuesta a cargos si algo se sale de ellos. **Compruébalo en su web: no está verificado aquí.**
- **«Out of capacity» al crear la A1:** es habitual. Reintenta más tarde.

## 2. Clave SSH (en el PC)
```powershell
ssh-keygen -t ed25519 -f "$HOME\.ssh\gymbot_oracle"
Get-Content "$HOME\.ssh\gymbot_oracle.pub"   # esto (la clave PÚBLICA) es lo que pegas en Oracle
```
La clave privada (`gymbot_oracle`, sin `.pub`) no sale nunca de tu PC.

## 3. Crear la instancia
- **Image:** Canonical Ubuntu 24.04 (la variante *aarch64* la elige sola al escoger la forma A1).
- **Shape:** VM.Standard.A1.Flex, con **1 OCPU y 6 GB** de memoria.
- **SSH keys:** pega la clave pública del paso 2.
- **Red:** la que crea por defecto. **No abras más puertos que el 22 (SSH).** El bot no recibe conexiones: es él quien pregunta a Telegram.
- Apunta la **IP pública** y sigue con [DESPLIEGUE.md](DESPLIEGUE.md).
