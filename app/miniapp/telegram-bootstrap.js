(() => {
  window.__NORIX_APP_STARTED = false;
  window.__NORIX_TELEGRAM_SDK_STATUS = "loading";

  let sdkSettled = false;
  let sdkTimeout;
  const publishSdkStatus = (status) => {
    window.__NORIX_TELEGRAM_SDK_STATUS = status;
    if (!sdkSettled) {
      sdkSettled = true;
      window.clearTimeout(sdkTimeout);
    }
    window.dispatchEvent(new Event("norix:telegram-sdk-status"));
  };

  const sdk = document.createElement("script");
  sdk.src = "https://telegram.org/js/telegram-web-app.js";
  sdk.async = true;
  sdk.onload = () => {
    publishSdkStatus(window.Telegram?.WebApp ? "ready" : "unavailable");
  };
  sdk.onerror = () => publishSdkStatus("error");
  sdkTimeout = window.setTimeout(() => publishSdkStatus("timeout"), 3000);
  document.head.append(sdk);

  window.__NORIX_APP_BOOT_TIMEOUT = window.setTimeout(() => {
    if (window.__NORIX_APP_STARTED) return;

    const message = "Mini App не удалось запустить. Обновите страницу.";
    const subtitle = document.getElementById("subtitle");
    const live = document.getElementById("pillLive");
    const assets = document.getElementById("assets");
    if (subtitle) subtitle.textContent = message;
    if (live) live.textContent = "ошибка";
    if (assets) {
      const notice = document.createElement("div");
      notice.className = "empty";
      notice.textContent = message;
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "link";
      retry.textContent = "Повторить";
      retry.addEventListener("click", () => window.location.reload());
      assets.replaceChildren(notice, retry);
    }
    console.error("Mini App bootstrap did not start before timeout");
  }, 15_000);
})();
