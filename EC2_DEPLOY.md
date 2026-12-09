# Deploy Pit Wall on AWS EC2

This guide uses Ubuntu 24.04 LTS, Gunicorn, systemd, and Nginx. Render deployment files are kept separately.

## 1. Prepare the source

Push this project to a GitHub repository. The `.gitignore` excludes the local virtual environment and FastF1 cache. If the repository is private, configure read-only GitHub access for the EC2 instance before cloning.

## 2. Create the EC2 instance

Launch an Ubuntu 24.04 LTS instance and create a security group with:

- SSH (TCP 22) allowed only from your IP address.
- HTTP (TCP 80) and HTTPS (TCP 443) allowed from the internet.
- Do not expose port 8000 or Flask's port 5000.

An Elastic IP is recommended if you plan to point a domain at the instance. Instance pricing depends on region and size; check the AWS pricing page before launching.

## 3. Install the app

Connect over SSH and run:

```bash
sudo apt update
sudo apt install -y git python3-venv python3-pip nginx
git clone https://github.com/OWNER/REPOSITORY.git /home/ubuntu/pit-wall
cd /home/ubuntu/pit-wall
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

Replace `OWNER/REPOSITORY` with the GitHub repository path.

## 4. Install and start the services

```bash
sudo cp /home/ubuntu/pit-wall/deploy/pit-wall.service /etc/systemd/system/
sudo cp /home/ubuntu/pit-wall/deploy/nginx-pit-wall-limits.conf /etc/nginx/conf.d/pit-wall-limits.conf
sudo cp /home/ubuntu/pit-wall/deploy/nginx-pit-wall.conf /etc/nginx/sites-available/pit-wall
sudo ln -s /etc/nginx/sites-available/pit-wall /etc/nginx/sites-enabled/pit-wall
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl enable --now pit-wall
sudo systemctl reload nginx
```

Open the instance's public IP over HTTP to verify the dashboard and `/api/health`.

## 5. Enable HTTPS for a domain

Point an A record at the instance's Elastic IP, then install and run Certbot:

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d YOUR_DOMAIN
```

Certbot updates the Nginx site for HTTPS. Replace `YOUR_DOMAIN` with the domain you control.

## Operations

```bash
sudo systemctl status pit-wall
sudo journalctl -u pit-wall -f
sudo systemctl restart pit-wall
```

The FastF1 cache is stored in `/home/ubuntu/pit-wall/f1cache` and persists on the instance's EBS volume. Back up the volume if retaining the cache matters. Team-radio transcription accepts only HTTPS MP3 URLs on `livetiming.formula1.com`.
