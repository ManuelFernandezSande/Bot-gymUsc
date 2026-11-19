# Crear la VM en Azure (Azure for Students, sin tarjeta)

Cuando la VM esté creada, sigue con [DESPLIEGUE.md](DESPLIEGUE.md) (usuario `azureuser`).
Comprobado el 06/11/2026 con una suscripción Azure for Students. Precios de lista de la API pública de Azure (Austria East), en USD.

## Lo que hay que saber antes
- **Sin tarjeta.** El crédito de estudiante caduca al año. Si se acaba, Azure desactiva los recursos: no hay factura posible.
- **Gratis 12 meses** (portal → «Servicios gratuitos»): 750 h/mes de VM Linux **B2ats v2** (x64) o **B2pts v2** (ARM), 2 discos SSD P6 de 64 GB y 15 GB/mes de salida. 750 h cubren una VM encendida todo el mes; dos VMs, no.
- **La IP pública no es gratis:** ~0,005 USD/h (~3,65 USD/mes). Se cobra mientras exista, aunque la VM esté apagada. Es el único gasto esperado.
- **Si la VM o el disco no entraran en lo gratuito:** ~7,9 + ~11,8 USD/mes. Por eso el presupuesto con aviso del paso 4.
- **1 GB de RAM** va justo para Chromium: `vm-setup.sh` añade 2 GB de swap y conviene mirar la memoria durante una reserva real (`docker stats`). Medido: ~540 MiB de RAM + ~180 MiB de swap en el pico.

## 1. Regiones permitidas
Las suscripciones de estudiante solo dejan crear recursos en unas pocas regiones (una directiva de Azure), y no en todas hay VMs para ti.
- **Qué regiones:** portal → «Directiva» → «Tareas» (*Assignments*) → la de regiones permitidas → «Parámetros».
- **En cuáles hay VMs:** Cloud Shell (`>_`, Bash, «No se requiere cuenta de almacenamiento»), cambiando la lista por tus regiones:
  ```bash
  for r in <región1> <región2>; do echo "== $r"; az vm list-skus -l $r --resource-type virtualMachines --size Standard_B2 --all -o table; done
  ```
  Busca `Standard_B2ats_v2` o `Standard_B2pts_v2`. `NotAvailableForSubscription, type: Location` = bloqueada en toda la región; `type: Zone ... zones: 3` = bloqueada solo en esa zona.
- Mejor una región europea: el login de la USC sale desde la IP de la VM.

## 2. Crear la VM
Portal → «Máquinas virtuales» → Crear → Máquina virtual de Azure. (El botón de «Servicios gratuitos» abre un formulario que puede ofrecer menos regiones.)
- **Datos básicos:** grupo de recursos nuevo; la región y una zona donde el tamaño esté disponible; tipo de seguridad «Inicio seguro»; imagen **Ubuntu Server 24.04 LTS – x64 Gen2** (o Arm64 con B2pts v2); tamaño **Standard_B2ats_v2**.
- **«Ejecución de Azure Spot con descuento»: sin marcar.** Una VM Spot puede apagarse en cualquier momento. En «Revisar y crear» debe poner **Priority: On-demand**.
- **Autenticación:** clave pública SSH, generar par nuevo; usuario `azureuser`.
- **Puertos de entrada:** solo **SSH (22)**. El bot no recibe conexiones.
- **Discos:** SSD prémium y tamaño **64 GiB (P6)** (por defecto pone 30 GiB, que no es el gratuito); «Eliminar con VM».
- **Redes:** grupo de seguridad «Básico»; marcar «Eliminar IP pública y NIC cuando se elimine la VM».
- **Administración, Supervisión, Avanzado:** lo que venga (sin alertas; diagnóstico de arranque activado permite la consola serie).

## 3. La clave
Al pulsar «Crear» se descarga **una sola vez** la clave privada (`.pem`). En PowerShell:
```powershell
Move-Item "$HOME\Downloads\<nombre>.pem" "$HOME\.ssh\<nombre>.pem"
icacls "$HOME\.ssh\<nombre>.pem" /inheritance:r /grant:r "$($env:USERNAME):R"
```
Si se pierde: VM → Ayuda → «Restablecer contraseña» → «Restablecer clave pública SSH» con una clave nueva (`ssh-keygen -t ed25519`).

## 4. Vigilar el gasto
- Crédito y gasto del mes: portal → «Education».
- **Presupuesto con aviso:** «Presupuestos» (Cost Management) → 5 USD/mes, alerta al 80 % a tu correo.
- A los 1–2 días, en «Análisis de costos», solo debería aparecer la IP pública (~0,12 USD/día).
- **Meses sin uso:** apagar la VM (detener y desasignar) y eliminar la IP pública. Al volver, crear una IP nueva y asociarla a la NIC.
