import os
from dotenv import load_dotenv
load_dotenv(override=True)

url = os.environ.get("LOCAL_DB_URL")

print(url)