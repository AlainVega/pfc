FROM python:3.14@sha256:91fb53497fc7f9e743f2ca75c2e1f55664f67b579bb9d0989304cc0634c6cbdc

WORKDIR /code

COPY . /code

RUN pip install --no-cache-dir --upgrade -r /code/requirements.txt

CMD ["fastapi", "run", "app/main.py", "--port", "80"]