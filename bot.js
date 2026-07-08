import { Builder, By, until } from 'selenium-webdriver';
import chrome from 'selenium-webdriver/chrome.js';
import { google } from 'googleapis';
import fs from 'fs/promises';
import path from 'path';

// --- CONFIGURATION & ENV VARIABLES ---
const NVIDIA_API_KEY = process.env.NVIDIA_API_KEY || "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";
const LOCAL_LLAMA_URL = process.env.LOCAL_LLAMA_URL || "http://localhost:11434/v1/chat/completions";
const TARGET_EMAIL = "dezoahr@gmail.com";

// Paths for Google OAuth
const TOKEN_PATH = path.join(process.cwd(), 'token.json');
const CREDENTIALS_PATH = path.join(process.cwd(), 'credentials.json');

// Helper to pause execution
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * 1. GMAIL OAUTH & INBOX CHECKER
 */
async function loadSavedCredentialsIfExist() {
  try {
    const credsContent = await fs.readFile(CREDENTIALS_PATH, 'utf8');
    const keys = JSON.parse(credsContent);
    const key = keys.installed || keys.web;
    const auth = new google.auth.OAuth2(key.client_id, key.client_secret, key.redirect_uris[0]);

    const tokenContent = await fs.readFile(TOKEN_PATH, 'utf8');
    const tokens = JSON.parse(tokenContent);
    auth.setCredentials(tokens);
    return auth;
  } catch (err) {
    return null;
  }
}

async function getGmailClient() {
  let auth = await loadSavedCredentialsIfExist();
  if (!auth) {
    console.log("❌ No saved token.json found. Please run your authorization script first to log in to:", TARGET_EMAIL);
    throw new Error("Gmail Authentication Required.");
  }
  return google.gmail({ version: 'v1', auth });
}

async function pollForVerificationCode(gmail, maxAttempts = 6, delayMs = 10000) {
  console.log(`📥 Polling Gmail inbox for ${TARGET_EMAIL}...`);
  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      const res = await gmail.users.messages.list({
        userId: 'me',
        q: 'is:unread',
        maxResults: 5
      });

      const messages = res.data.messages || [];
      for (const msg of messages) {
        const messageData = await gmail.users.messages.get({ userId: 'me', id: msg.id });
        const snippet = messageData.data.snippet || "";
        
        // Match a standard 6-digit numeric verification code as an example
        const codeMatch = snippet.match(/\b\d{6}\b/);
        if (codeMatch) {
          console.log(`✅ Verification Code Found: ${codeMatch[0]}`);
          
          // Mark as read so it isn't picked up again next cycle
          await gmail.users.messages.batchModify({
            userId: 'me',
            ids: [msg.id],
            resource: { removeLabelIds: ['UNREAD'] }
          });
          
          return codeMatch[0];
        }
      }
    } catch (error) {
      console.error(`⚠️ Error during mail poll attempt ${attempt}:`, error.message);
    }
    if (attempt < maxAttempts) {
      console.log(`⏱️ Code not found yet. Waiting ${delayMs / 1000}s (Attempt ${attempt}/${maxAttempts})...`);
      await sleep(delayMs);
    }
  }
  throw new Error("❌ Timeout: Failed to find validation code in Gmail inbox.");
}

/**
 * 2. LOCAL LLAMA ORCHESTRATION SERVER INTERFACE
 */
async function queryLocalLlama(prompt) {
  try {
    const response = await fetch(LOCAL_LLAMA_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: "mistral-7b",
        messages: [{ role: "user", content: prompt }],
        temperature: 0.5
      })
    });
    const data = await response.json();
    return data.choices[0].message.content.trim();
  } catch (error) {
    console.error("⚠️ Failed to reach local llama-server:", error.message);
    return null;
  }
}

/**
 * 3. NVIDIA VISION CAPTCHA SOLVER
 */
async function solveCaptchaWithNvidia(driver, captchaImgElement) {
  try {
    console.log("📸 Capturing element screenshot directly to base64...");
    await driver.executeScript("arguments[0].scrollIntoView({block: 'center'});", captchaImgElement);
    await sleep(500);

    // Snapshot individual element directly from memory
    const imageBase64 = await captchaImgElement.takeScreenshot();

    console.log("🚀 Dispatching payload to NVIDIA Llama 3.2 Vision API...");
    const response = await fetch("https://integrate.api.nvidia.com/v1/chat/completions", {
      method: 'POST',
      headers: {
        "Authorization": `Bearer ${NVIDIA_API_KEY}`,
        "Accept": "application/json",
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        model: "meta/llama-3.2-11b-vision-instruct",
        messages: [
          { role: "system", content: "Output only the 5-character CAPTCHA code. No other text." },
          {
            role: "user",
            content: [
              { type: "image_url", image_url: { url: `data:image/png;base64,${imageBase64}` } },
              { type: "text", text: "CAPTCHA text (5 alphanumeric characters):" }
            ]
          }
        ],
        max_tokens: 10,
        temperature: 0.2,
        top_p: 0.1,
        stream: false
      })
    });

    if (!response.ok) throw new Error(`NVIDIA HTTP Error: ${response.status}`);

    const result = await response.json();
    const rawText = result.choices[0].message.content;
    console.log(`📩 Raw Vision Output: "${rawText.trim()}"`);

    const matches = rawText.match(/[A-Za-z0-9]+/g);
    const captchaText = matches ? matches[matches.length - 1] : "";

    if (captchaText && captchaText.length === 5) {
      console.log(`✅ CAPTCHA parsed: ${captchaText}`);
      return captchaText;
    } else {
      console.warn(`⚠️ Unexpected format returned: "${captchaText}"`);
      return "";
    }
  } catch (error) {
    console.error("❌ NVIDIA Solver Exception:", error.message);
    return "";
  }
}

/**
 * 4. MAIN AUTOMATION ROUTINE
 */
async function runBot() {
  // Initialize Gmail instance early to confirm access credentials
  const gmail = await getGmailClient();

  // Configure Chrome options for background processing
  const options = new chrome.Options();
  options.addArguments('--headless=new'); 
  options.addArguments('--no-sandbox');
  options.addArguments('--disable-dev-shm-usage');
  options.addArguments('--window-size=1920,1080');

  const driver = await new Builder()
    .forBrowser('chrome')
    .setChromeOptions(options)
    .build();

  try {
    console.log("🌐 Starting target browser workflow...");
    
    // REPLACE THIS: Your target URL
    await driver.get('https://example.com/signup-or-login'); 
    await sleep(2000);

    // --- SAMPLE WORKFLOW: HANDLING CAPTCHA ---
    try {
      // Look for a captcha image on the page (Adjust selectors to target platform)
      const captchaImgElement = await driver.findElement(By.css("img.captcha-image, [src*='captcha']"));
      if (captchaImgElement) {
        console.log("🔍 CAPTCHA challenge detected on page.");
        const solvedText = await solveCaptchaWithNvidia(driver, captchaImgElement);
        
        if (solvedText) {
          const inputField = await driver.findElement(By.css("input[name='captcha'], #captcha_input"));
          await inputField.sendKeys(solvedText);
          console.log("⌨️ Filled solved CAPTCHA code into form.");
        }
      }
    } catch (err) {
      console.log("ℹ️ No CAPTCHA element present during this lifecycle step.");
    }

    // --- SAMPLE WORKFLOW: TRIGGERING EMAIL & READING VERIFICATION CODE ---
    // Perform registration actions...
    // await driver.findElement(By.id('submit-btn')).click();

    // Fetch dynamic codes sent to your tracking account mailbox
    // const code = await pollForVerificationCode(gmail);
    // const codeInput = await driver.findElement(By.id('email-code-input'));
    // await codeInput.sendKeys(code);

    console.log("🏁 Operational logic completed successfully.");

  } catch (error) {
    console.error("🚨 Critical Error encountered during bot run:", error);
  } finally {
    console.log("🔌 Closing browser driver session.");
    await driver.quit();
  }
}

// Fire execution
runBot();
