# gymbot-usc

Bot de Telegram que gestiona por ti las sesiones del gimnasio de la USC (Acondicionamiento físico en sala en el Campus de Santiago) en la web de Deportes de la USC. 
Le escribes `reserva lunes 1840` y eso hace.

> ⚠️ **Proyecto no oficial**, sin relación con la USC. Úsalo bajo tu responsabilidad: lee [Avisos](#avisos).

## Qué hace
- **Reserva, cambia y anula** desde Telegram, sin abrir la web.
- **Vigila franjas llenas**: si se libera una plaza, la reserva o te cambia a ella si ya tienes una sesion el mismo dia.
- **Cola**: si ya tienes las 3 reservas pendientes que permite la web, guarda la petición y la reserva en cuanto se libera una de tus sesiones.
- **Avisos**: te manda un aviso 2 h antes de cada sesión, cuando se va a acabar el abono y si tienes una penalización.
- **Modo seguro** (opcional): 2 h antes te pregunta si vas; si no contestas, anula la reserva a tiempo para que no te penalicen (1h15min antes de que empiece la sesion).

Es para **una sola persona**: cada uno monta su propio bot, con sus credenciales.

## Comandos
| Escribes | Qué pasa |
|---|---|
| `reserva lunes 1840` | Reserva esa franja. Si ese día ya tienes otra, la **cambia**. Si está llena, te da opciones (esperar a que se libere y cambiar, seleccionar otra hora…). |
| `vigilar lunes 2010` | Vigila una franja llena y la reserva cuando se libere (si ese día ya tienes otra, solo te avisa). |
| `horarios martes` | Franjas de ese día y su ocupación. |
| `reservas` · `vigilancias` · `cola` | Lo que tienes en cada una. |
| `quitar reserva jueves` | Anula (pide confirmación). También `quitar vigilancia …` y `quitar cola …`. |
| `modo seguro sí` / `no` | Activa o desactiva el modo seguro. |
| `estado` | Abono, penalización y modo seguro. |
| `ayuda` | Todos los comandos. |

## Cómo se comporta
- **Vigilar consulta la web cada 2 minutos** hasta que acaba esa sesión. Reserva sola hasta que empieza (o hasta 1 h 15 antes, con el modo seguro); después solo te avisa con un botón.
- **Nunca paga**: si la web muestra un importe mayor que 0 €, para. Fuera de las fechas de tu abono no reserva.
- **Cambiar no es anular y reservar**: usa la función «cambiar» de la web, para no quedarte sin plaza entre medias.
- **Cuida tu cuenta**: reutiliza la sesión, y si la contraseña falla 2 veces seguidas se bloquea hasta que lo desbloquees tú.
- **No reintenta a ciegas** y relee tu cuenta antes de hacer nada por su cuenta.
- **Solo responde a tu chat** de Telegram.

## Modo prueba y modo real
Recién instalado, el bot **no hace nada de verdad**: recorre la web igual que en real, pero se para justo antes del clic final y te dice «habría reservado…». Así compruebas que funciona sin tocar tus reservas.

Cuando te fíes, lo pasas a real cambiando dos líneas del fichero de configuración (`DRY_RUN` y `AUTO_DRY_RUN`). Hay tres posiciones:

|    Posición    |    `DRY_RUN`    |    `AUTO_DRY_RUN`    |    Lo que le pides tú    |    Lo que hace solo    |
|----------------|-----------------|----------------------|--------------------------|------------------------|
| Prueba (por defecto) |    1     |           1           |    Solo dice qué haría   |   Solo dice qué haría  |
|  Real a medias |        0       |           1           |    Lo hace de verdad     | Solo dice qué haría    |
|      Real      |        0       |           0           |    Lo hace de verdad     | Lo hace de verdad, sin preguntarte  |

- **Lo que le pides tú:** `reserva`, `quitar reserva`…
- **Lo que hace solo:** las reservas o cambios que estan en cola o en una vigilancia, y anular en modo seguro.


## Dónde ponerlo: una máquina encendida siempre
El bot tiene que estar encendido en todo momento para vigilar, avisar y anular a su hora: si lo tienes en tu ordenador, deja de funcionar cuando lo apagas. Lo recomendado es una **máquina virtual (VM) en la nube**, un ordenador alquilado que está siempre encendido.

**Opciones:**
- **Azure for Students:** gratis con el correo de la universidad y sin tarjeta. La VM `B2ats v2` entra en las 750 h/mes gratuitas del primer año (y un mes tiene como mucho 744 h). Solo se paga la IP pública, unos 3–4 € al mes, que salen del crédito de estudiante que da Azure (sobre 90 US$ para un año).
- **Oracle Cloud Always Free:** más memoria, pero pide tarjeta.

**Guías paso a paso** (carpeta `deploy/`):
1. Crear la VM: [Azure](deploy/AZURE.md) u [Oracle](deploy/ORACLE.md).
2. Instalar y encender el bot en ella, igual en las dos: [deploy/DESPLIEGUE.md](deploy/DESPLIEGUE.md). Incluye instalar Docker, poner tus datos privados (usuario y contraseña de la USC, token y chat id de Telegram) y arrancar el bot.

Necesita poca potencia, pero el navegador que usa por dentro llega a ~700 MB de memoria mientras trabaja: con 1 GB de RAM hace falta swap (memoria extra en el disco; la guía la pone sola).

**Además necesitas:**
- una cuenta de la USC con el **abono** de la sala;
- un **bot de Telegram** propio (se crea gratis con @BotFather) y tu chat id.

Tus credenciales viven **solo en tu máquina**, en un fichero fuera del código (`env.example` es la plantilla). No van al repositorio, ni a los logs, ni a Telegram.

## Avisos
- **No es oficial.** Si la web de la USC cambia, el bot puede dejar de funcionar o fallar.
- **Tus credenciales son tuyas.** Según la normativa TIC de la USC son personales e intransferibles: nunca uses las de otra persona.
- **Declaraciones en tu nombre.** Al confirmar cada reserva, el bot marca las dos casillas de la web: el consentimiento y la declaración de no tener enfermedad ni limitación para la actividad. Úsalo solo si eso es cierto en tu caso.
- **Riesgo para tu cuenta.** La normativa TIC (art. 22.3) permite a la USC suspender una cuenta de forma preventiva ante un incumplimiento, y es también la de tu correo. No conozco una prohibición expresa del uso automatizado, pero tampoco una autorización.
- **Las normas de la sala siguen valiendo**: si reservas y no vas sin justificarlo, te penalizan (4 días sin reservar).

## Licencia
[MIT](LICENSE).
