let csrfToken = "";
const statusEl = document.getElementById("status");
const outputEl = document.getElementById("output");
const generateBtn = document.getElementById("generate");

async function getCsrf() {
  const response = await fetch("/api/csrf", { credentials: "same-origin" });
  if (!response.ok) throw new Error("Could not initialize secure session. Sign in again.");
  const data = await response.json();
  csrfToken = data.token || "";
}

document.querySelectorAll(".prompt-pick").forEach(button => {
  button.addEventListener("click", () => {
    document.getElementById("prompt").value = button.dataset.prompt || "";
    document.getElementById("prompt").focus();
  });
});

function showAssets(assets) {
  outputEl.className = "output";
  outputEl.replaceChildren();
  assets.forEach(asset => {
    const element = asset.media === "video"
      ? document.createElement("video")
      : document.createElement("img");
    element.src = asset.url;
    if (asset.media === "video") {
      element.controls = true;
      element.playsInline = true;
    } else {
      element.alt = "AI-generated artwork";
      element.loading = "lazy";
    }
    outputEl.appendChild(element);

    const link = document.createElement("a");
    link.href = asset.url;
    link.download = asset.filename;
    link.textContent = `Open / save ${asset.media}`;
    link.rel = "noopener";
    outputEl.appendChild(link);
  });
}

async function pollJob(id) {
  for (let attempt = 0; attempt < 180; attempt++) {
    await new Promise(resolve => setTimeout(resolve, 3000));
    const response = await fetch(`/api/jobs/${encodeURIComponent(id)}`, {
      credentials: "same-origin"
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not check generation status.");
    if (data.status === "completed" && data.assets.length) {
      showAssets(data.assets);
      statusEl.textContent = "Generation complete.";
      return;
    }
    if (data.status === "failed") {
      throw new Error("The AI workflow failed. Check the ComfyUI console.");
    }
    statusEl.textContent = `Generating… (${attempt + 1}/180)`;
  }
  throw new Error("This generation is taking too long. Check the AI server.");
}

generateBtn.addEventListener("click", async () => {
  generateBtn.disabled = true;
  statusEl.textContent = "Sending request to your private AI server…";
  outputEl.className = "output empty";
  outputEl.textContent = "Waiting for generation…";
  try {
    if (!csrfToken) await getCsrf();
    const response = await fetch("/api/generate", {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrfToken},
      body: JSON.stringify({
        kind: document.getElementById("kind").value,
        prompt: document.getElementById("prompt").value
      })
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Generation request failed.");
    await pollJob(data.prompt_id);
  } catch (error) {
    statusEl.textContent = error.message;
    outputEl.textContent = "No output yet.";
  } finally {
    generateBtn.disabled = false;
  }
});

getCsrf().catch(error => {
  statusEl.textContent = error.message;
  generateBtn.disabled = true;
});
