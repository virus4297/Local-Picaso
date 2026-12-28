# LocalVision (Local Picaso)

A self-hosted photo library that finds the faces in your photos and groups them by person. Everything runs on your own machine (a PC, Mac or Raspberry Pi). Your photos never leave it unless you turn on the public link.

![How it works](Local%20Vision%20FlowChart.png)

## 1. Get it running (once)

You need Docker installed (Docker Desktop on Windows or Mac, or Docker on a Pi or Linux machine).

1. Download the code:
   ```bash
   git clone https://github.com/virus4297/Local-Picaso.git
   cd Local-Picaso
   ```
2. Optional but recommended: set a password by creating a file called `.env` in that folder with this line:
   ```
   LOCALVISION_PASSWORD=pick-something
   ```
   You can also set `LOCALVISION_USER` (default `admin`).
3. Start it:
   ```bash
   docker compose up --build -d
   ```
   The first build takes a while because the face libraries are large.

## 2. Add photos

Copy your `.jpg`, `.jpeg` or `.png` files into the `data/photos/` folder inside `Local-Picaso`. Subfolders are fine. It checks that folder every 10 seconds and processes new photos by itself.

The first photo is slower because it downloads the face-recognition model (about 92 MB) once into `data/models/`.

## 3. Open the dashboard

Go to **http://localhost:8000/ui/index.html** in your browser. If you set a password, log in with your username and password.

- **People Found:** one card per person.
  - Type a name and press **Save** to name someone.
  - **Click a face** to open that person's page with all their photos.
- **On a person's page:**
  - **Same person as… → Merge:** use this when one person was split into two cards.
  - **Not them:** a face that doesn't belong gets its own new card.
  - **Move to…:** sends a face to a different person.
- **Grey cards:** faces it couldn't recognise. Use **Assign to…** to put each one with a person.
- **Gallery:** all processed photos. Click one to see it full size.

The page refreshes every 5 seconds, so new photos appear while you watch.

## 4. Open it from your phone or elsewhere (optional)

- **On your home Wi-Fi:** go to `http://<computer's-IP>:8000/ui/index.html`.
- **From anywhere:** set a password first, then run:
  ```bash
  docker compose --profile tunnel up -d
  ```
  Then run `docker compose logs cloudflared` and find the `https://….trycloudflare.com` link. Add `/ui/index.html` to the end of it.

## Everyday commands

| What | Command |
| --- | --- |
| Stop it | `docker compose down` |
| See what it's doing or check for errors | `docker compose logs -f backend` |
| Update to the latest version | `git pull origin main` then `docker compose up --build -d` |

Deleting a photo from `data/photos/` also removes it and its faces from the app.

To start over (for example, to regroup every face from scratch), stop the app and delete `data/localvision.db`, `data/faces/` and `data/thumbnails/`. Your photos are kept and processed again, but names you've entered are lost.

## For developers

See [`frontend/readme.txt`](frontend/readme.txt) for how the code is organised: the FastAPI backend, the folder scanner, the face engine, the API endpoints and where to make changes.
