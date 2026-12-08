from fastapi import FastAPI
from fastapi.responses import FileResponse
from pathlib import Path

app = FastAPI()

@app.get("/gtfs-st.zip")
def get_gtfs_schedule() -> FileResponse:
    """Sirve el GTFS completo validado, independientemente del directorio actual."""
    gtfs_path = Path(__file__).resolve().parents[1] / 'gtfs18-completo.zip'
    return FileResponse(
        path=gtfs_path,
        filename="gtfs-st.zip",
        media_type="application/zip",
    )
