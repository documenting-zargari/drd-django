## Installation

Outside of this repo's directory, create a virtual environment.

    python3 -m venv env

Activate it.

    source env/bin/activate

In the main folder of this repo, install the dependencies.

    pip install -r requirements.txt


## Development server

Run the development server:

    python manage.py runserver


## Audio uploads

`/audio/` lets editors upload, replace and delete MP3 recordings (see
`data/audio.py`). Files go to `AUDIO_ROOT/<sample>/`, the same folder the
client's nginx serves at `/mp3/`. On the cluster this is the SMB share
(`001_src/001_01_rms/mp3` for prod, `…/mp3_dev` for beta), which must also be
mounted into the Django pod. `AUDIO_ROOT` has no default: while it is unset,
uploads answer 503 instead of writing into the container. `AUDIO_MAX_MB`
caps the file size (default 25).

Locally: `AUDIO_ROOT=/path/to/mp3` in `.env`.
