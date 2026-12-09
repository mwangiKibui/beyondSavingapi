import { initializeApp } from "https://www.gstatic.com/firebasejs/12.7.0/firebase-app.js";
import { deleteToken, getMessaging, getToken, isSupported } from "https://www.gstatic.com/firebasejs/12.7.0/firebase-messaging.js";

const form = document.querySelector("#setup");
const status = document.querySelector("#status");
const tokenField = document.querySelector("#token-field");
const token = document.querySelector("#token");
const submit = form.querySelector("button");
const reset = document.querySelector("#reset");
const requiredFields = ["apiKey", "appId", "projectId", "messagingSenderId"];
const publicFields = [...requiredFields, "authDomain", "storageBucket"];

let messaging;
let worker;

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const vapidKey = document.querySelector("#vapid").value.trim();
  let config;
  try {
    const parsed = JSON.parse(document.querySelector("#config").value);
    if (!requiredFields.every((key) => typeof parsed?.[key] === "string" && parsed[key].trim())) {
      throw new Error("Missing Firebase configuration");
    }
    config = Object.fromEntries(publicFields.filter((key) => typeof parsed[key] === "string").map((key) => [key, parsed[key]]));
  } catch {
    status.textContent = "Enter the Firebase web app configuration as JSON.";
    return;
  }

  submit.disabled = true;
  let registered = false;
  try {
    if (!window.isSecureContext || !("Notification" in window)) {
      status.textContent = "Open this page in a browser with push support on localhost or HTTPS.";
      return;
    }
    if (await Notification.requestPermission() !== "granted") {
      status.textContent = "Allow notifications for this site to run the test.";
      return;
    }
    if (!(await isSupported())) {
      status.textContent = "Push messaging is unavailable in this browser session.";
      return;
    }

    const query = new URLSearchParams(config);
    worker = await navigator.serviceWorker.register(`./firebase-messaging-sw.js?${query}`);
    const activeWorker = await navigator.serviceWorker.ready;
    messaging = getMessaging(initializeApp(config, config.appId));
    token.value = await getToken(messaging, { vapidKey, serviceWorkerRegistration: activeWorker });
    if (!token.value) throw new Error("Firebase did not return a token");
    tokenField.hidden = false;
    registered = true;
    status.textContent = "Copy the token into Firebase’s test notification dialog, then put this tab in the background.";
  } catch {
    status.textContent = "Firebase registration failed. Check the web app configuration, push key and any existing subscription.";
  } finally {
    submit.disabled = registered;
  }
});

reset.addEventListener("click", async () => {
  reset.disabled = true;
  try {
    await deleteToken(messaging);
    await worker.unregister();
    token.value = "";
    tokenField.hidden = true;
    submit.disabled = false;
    status.textContent = "Removed the test subscription.";
  } catch {
    status.textContent = "The subscription could not be removed. Clear this test site’s data in your browser.";
  } finally {
    reset.disabled = false;
  }
});
