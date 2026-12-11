# Recorte API

API FastAPI para analizar videos públicos y convertirlos a MP4 o MP3. El frontend está en el repositorio [Edithson1/download-video](https://github.com/Edithson1/download-video).

## Despliegue en Render

1. En Render elige **New → Blueprint** y selecciona `Edithson1/download-video-back`. Render lee `render.yaml` y prepara un **Web Service** Python en el plan Free.
2. En `FRONTEND_ORIGINS` escribe el origen del sitio que abre el botón **Visit** en tu proyecto de Vercel. Para permitir varios dominios, sepáralos con comas.
3. Cuando Render muestre el servicio como activo, copia su URL HTTPS. En Vercel, define `RENDER_API_URL` con esa URL y vuelve a desplegar el frontend.

Si creas el Web Service manualmente, usa el entorno **Python 3** con estos valores.

| Ajuste | Valor |
| --- | --- |
| Branch | `main` |
| Root Directory | Raíz del repositorio |
| Build Command | `python -m pip install -r requirements.txt` |
| Start Command | `python -m uvicorn app:app --host 0.0.0.0 --port $PORT` |
| Health Check Path | `/health` |
| Environment | `FRONTEND_ORIGINS` con el dominio del frontend |

Render lee la versión de Python desde `.python-version`. El plan Free puede tardar alrededor de un minuto en responder después de un periodo de inactividad. La API procesa y elimina sus archivos temporales en cada solicitud.

## Ejecución local

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m uvicorn app:app --port 8000
```

Por defecto, la API admite un frontend local servido en `http://127.0.0.1:4173` o `http://localhost:4173`. Ejecuta las pruebas con `.venv\Scripts\python.exe -m unittest discover -s tests`.

## API

| Ruta | Entrada JSON | Respuesta |
| --- | --- | --- |
| `GET /health` | | `{"status":"ok"}`. |
| `POST /api/inspect` | `{"url":"https://youtu.be/…"}` | Título, plataforma, duración en segundos y calidades por formato. |
| `POST /api/download` | `{"url":"https://youtu.be/…","format":"mp4","quality":720}` | MP4 completo, con el título en el nombre de archivo. |
| `POST /api/download` | `{"url":"https://youtu.be/…","format":"mp3","quality":96,"start":15.5,"end":30}` | MP3 a 96 kbps del intervalo en segundos. |
| `POST /api/convert-file?format=mp4&quality=480` | Cuerpo binario `application/octet-stream` con un MP4 de hasta 80 MB. | MP4 convertido en Render. También admite MP3 como salida y `start` y `end` para el recorte. |

`format` es opcional y se usa MP4 por defecto. `quality` es una de las calidades devueltas por `/api/inspect`. El valor `null` o la omisión aplica una calidad automática. El navegador puede leer `Content-Disposition` y `X-Video-Length` desde los orígenes admitidos.

La carga admite `X-Recorte-Filename` con el nombre original codificado para URL. Render convierte el MP4 y elimina sus temporales tras la solicitud. Esta opción permite usar la conversión cuando YouTube exige una verificación para el enlace.

Los errores devuelven `error` y `message`. Un origen web ajeno a la configuración recibe 403. Un enlace o intervalo inválido da 400, un video o formato inaccesible da 422, una instancia ocupada da 503 y un procesamiento agotado da 504.
