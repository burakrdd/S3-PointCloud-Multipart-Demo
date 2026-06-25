### Run Server without Docker

fastapi dev

### Update requirements.txt

```bash
pip install pipreqs
```

Using `--force` overwrites the requirements.txt

```bash
pipreqs . --force
```

### Run Server with Docker

Build image:

```bash
docker build -t upload-demo .
```

Run Docker Compose:

```bash
docker compose up --build -d
```
