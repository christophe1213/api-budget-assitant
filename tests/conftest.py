import os

# Tests hermétiques : on ignore un éventuel fichier .env local.
os.environ["SKIP_DOTENV"] = "1"
