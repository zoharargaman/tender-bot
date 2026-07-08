import requests
import os

API_KEY = os.getenv("ECONSULATE_API_KEY")
API_URL = os.getenv("ECONSULATE_API_URL", "https://api.econsulate.com/solve")

def solve_captcha(image_data: bytes) -> str:
    response = requests.post(
        API_URL,
        files={"image": image_data},
        data={"key": API_KEY}
    )
    response.raise_for_status()
    return response.json()["token"]
