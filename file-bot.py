import requests
import time
import re
import os
from openai import OpenAI
from requests.auth import HTTPBasicAuth

# ================= CONFIGURATION =================

# 1. OpenAI API Key (from the environment, never hardcode it)
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]

# 2. Nextcloud Share Link (from the environment)
SHARE_LINK = os.environ["SHARE_LINK"]

# 3. Bot Settings
CHECK_INTERVAL = 10
MARKER = ":"
# Choose your OpenAI model (e.g., gpt-4o, gpt-4-turbo, gpt-3.5-turbo)
MODEL_NAME = "gpt-5" 

# ================= SETUP =================

# Initialize the OpenAI client
client = OpenAI(api_key=OPENAI_API_KEY)

def get_webdav_url(share_link):
    """Constructs the direct WebDAV URL for a single file share."""
    share_link = share_link.rstrip('/')
    token = share_link.split('/')[-1]
    base_url = share_link.split('/s/')[0]
    webdav_url = f"{base_url}/public.php/webdav"
    return webdav_url, token

def read_file(url, auth):
    try:
        response = requests.get(url, auth=auth)
        if response.status_code == 200:
            return response.text
        else:
            print(f"Error reading: {response.status_code} - {response.reason}")
            return None
    except Exception as e:
        print(f"Read connection error: {e}")
        return None

def write_file(url, content, auth):
    try:
        response = requests.put(url, data=content.encode('utf-8'), auth=auth)
        return response.status_code in [200, 201, 204]
    except Exception as e:
        print(f"Write connection error: {e}")
        return False

def generate_answer(question):
    """Generates an answer using OpenAI."""
    try:
        print(f"Generating answer for: {question}...")
        completion = client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {"role": "user", "content": question}
            ],
            max_completion_tokens=10240,
        )
        return completion.choices[0].message.content.strip()
    except Exception as e:
        return f"[OpenAI Error: {e}]"

# ================= MAIN LOOP =================

def main():
    print(f"--- Nextcloud Direct File Bot (OpenAI) Started ---")
    
    target_url, token = get_webdav_url(SHARE_LINK)
    auth = HTTPBasicAuth(token, "")

    print(f"Watching: {SHARE_LINK}")
    print("Listening for [[questions]]...")

    while True:
        content = read_file(target_url, auth)

        if content:
            modified = False
            matches = list(re.finditer(r"\[\[(.*?)\]\]", content))

            for match in reversed(matches):
                start, end = match.span()
                question_text = match.group(1)

                # Check if already answered
                chunk_after = content[end:end+len(MARKER)+20]

                if MARKER not in chunk_after:
                    answer = generate_answer(question_text)
                    timestamp = time.strftime("%H:%M")
                    formatted_answer = f"\n\n> {MARKER} ({timestamp})\n> {answer}\n\n"

                    content = content[:end] + formatted_answer + content[end:]
                    modified = True

            if modified:
                print("New question found. updating file...")
                if write_file(target_url, content, auth):
                    print("Success!")

        time.sleep(CHECK_INTERVAL)

if __name__ == "__main__":
    main()