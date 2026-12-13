#!/bin/sh
# Prints random values to paste into .env (needs openssl; on Windows run inside WSL or Git Bash)
echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)"
echo "JWT_SECRET=$(openssl rand -hex 32)"
echo "FERNET_KEY=$(openssl rand -base64 32 | tr '+/' '-_')"
