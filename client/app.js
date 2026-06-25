const elements = {
  backendUrl: document.querySelector("#backend-url"),
  batchSize: document.querySelector("#batch-size"),
  fileInput: document.querySelector("#file-input"),
  startBtn: document.querySelector("#start-btn"),
  uploadBtn: document.querySelector("#upload-btn"),
  completeBtn: document.querySelector("#complete-btn"),
  abortBtn: document.querySelector("#abort-btn"),
  runBtn: document.querySelector("#run-btn"),
  resetBtn: document.querySelector("#reset-btn"),
  stateOutput: document.querySelector("#state-output"),
  logOutput: document.querySelector("#log-output"),
  progress: document.querySelector("#progress"),
  progressLabel: document.querySelector("#progress-label"),
  statusFilename: document.querySelector("#status-filename"),
  statusSize: document.querySelector("#status-size"),
  statusPartSize: document.querySelector("#status-part-size"),
  statusTotalParts: document.querySelector("#status-total-parts"),
  statusUploadedParts: document.querySelector("#status-uploaded-parts"),
  statusUploadId: document.querySelector("#status-upload-id"),
};

const state = {
  file: null,
  upload: null,
  uploadedParts: [],
  completed: false,
  busy: false,
};

function log(message, payload) {
  const timestamp = new Date().toLocaleTimeString();
  const lines = [`[${timestamp}] ${message}`];
  if (payload !== undefined) {
    lines.push(JSON.stringify(payload, null, 2));
  }
  elements.logOutput.textContent = `${lines.join("\n")}\n\n${elements.logOutput.textContent}`;
}

function formatBytes(value) {
  if (!Number.isFinite(value) || value <= 0) {
    return "-";
  }

  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value;
  let index = 0;

  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }

  return `${size.toFixed(index === 0 ? 0 : 2)} ${units[index]}`;
}

function getBackendUrl() {
  return elements.backendUrl.value.trim().replace(/\/+$/, "");
}

function getBatchSize() {
  const value = Number.parseInt(elements.batchSize.value, 10);
  if (!Number.isFinite(value) || value < 1) {
    return 10;
  }
  return Math.min(value, 100);
}

function getSelectedFile() {
  const file = elements.fileInput.files?.[0];
  if (!file) {
    throw new Error("Select a .las file first.");
  }
  if (!file.name.toLowerCase().endsWith(".las")) {
    throw new Error("Only .las files are accepted.");
  }
  return file;
}

function syncUi() {
  const file = state.file;
  const upload = state.upload;

  elements.statusFilename.textContent = file?.name ?? "-";
  elements.statusSize.textContent = file ? formatBytes(file.size) : "-";
  elements.statusPartSize.textContent = upload ? formatBytes(upload.part_size) : "-";
  elements.statusTotalParts.textContent = upload ? String(upload.total_parts) : "-";
  elements.statusUploadedParts.textContent = String(state.uploadedParts.length);
  elements.statusUploadId.textContent = upload?.upload_id ?? "-";

  const progressMax = upload?.total_parts ?? 1;
  elements.progress.max = progressMax;
  elements.progress.value = Math.min(state.uploadedParts.length, progressMax);

  if (!upload) {
    elements.progressLabel.textContent = "No upload in progress.";
  } else if (state.completed) {
    elements.progressLabel.textContent = "Upload completed.";
  } else {
    elements.progressLabel.textContent = `${state.uploadedParts.length} / ${progressMax} parts uploaded.`;
  }

  elements.stateOutput.textContent = JSON.stringify(
    {
      file: file
        ? {
            name: file.name,
            size: file.size,
            type: file.type || "application/octet-stream",
          }
        : null,
      upload: state.upload,
      uploadedParts: state.uploadedParts,
      completed: state.completed,
    },
    null,
    2,
  );

  for (const button of [
    elements.startBtn,
    elements.uploadBtn,
    elements.completeBtn,
    elements.abortBtn,
    elements.runBtn,
    elements.resetBtn,
  ]) {
    button.disabled = state.busy;
  }
}

async function requestJson(path, body) {
  const response = await fetch(`${getBackendUrl()}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });

  const text = await response.text();
  const data = text ? JSON.parse(text) : null;

  if (!response.ok) {
    throw new Error(data?.detail ? JSON.stringify(data.detail) : `Request failed: ${response.status}`);
  }

  return data;
}

function setBusy(value) {
  state.busy = value;
  syncUi();
}

function resetState({ keepFile = true } = {}) {
  state.file = keepFile ? elements.fileInput.files?.[0] ?? null : null;
  state.upload = null;
  state.uploadedParts = [];
  state.completed = false;

  if (!keepFile) {
    elements.fileInput.value = "";
  }

  syncUi();
}

async function startUpload() {
  state.file = getSelectedFile();
  state.uploadedParts = [];
  state.completed = false;

  const payload = {
    filename: state.file.name,
    file_size_bytes: state.file.size,
    content_type: state.file.type || "application/octet-stream",
  };

  log("Starting multipart upload", payload);
  state.upload = await requestJson("/s3/multipart/start", payload);
  log("Multipart upload created", state.upload);
  syncUi();
}

async function presignPartBatch(partNumbers) {
  const payload = {
    key: state.upload.key,
    upload_id: state.upload.upload_id,
    part_numbers: partNumbers,
  };

  log("Requesting presigned URLs", payload);
  const response = await requestJson("/s3/multipart/presign-parts", payload);
  log("Received presigned URLs", response);
  return response.parts;
}

async function uploadAllParts() {
  if (!state.upload) {
    throw new Error("Start an upload first.");
  }

  const alreadyUploaded = new Set(state.uploadedParts.map((part) => part.part_number));
  const pendingParts = [];

  for (let partNumber = 1; partNumber <= state.upload.total_parts; partNumber += 1) {
    if (!alreadyUploaded.has(partNumber)) {
      pendingParts.push(partNumber);
    }
  }

  if (pendingParts.length === 0) {
    log("All parts are already uploaded.");
    return;
  }

  const batchSize = getBatchSize();

  for (let index = 0; index < pendingParts.length; index += batchSize) {
    const batchNumbers = pendingParts.slice(index, index + batchSize);
    const presignedParts = await presignPartBatch(batchNumbers);

    for (const part of presignedParts) {
      const startByte = (part.part_number - 1) * state.upload.part_size;
      const endByte = Math.min(startByte + state.upload.part_size, state.file.size);
      const blob = state.file.slice(startByte, endByte);

      log(`Uploading part ${part.part_number}`, {
        startByte,
        endByte,
        size: blob.size,
      });

      const response = await fetch(part.url, {
        method: "PUT",
        body: blob,
        headers: {
          "Content-Type": state.file.type || "application/octet-stream",
        },
      });

      if (!response.ok) {
        throw new Error(`Part ${part.part_number} upload failed: ${response.status}`);
      }

      const etag = response.headers.get("ETag");
      if (!etag) {
        throw new Error(`Part ${part.part_number} upload succeeded but ETag header was missing.`);
      }

      state.uploadedParts.push({
        part_number: part.part_number,
        etag,
      });
      state.uploadedParts.sort((a, b) => a.part_number - b.part_number);

      syncUi();
      log(`Uploaded part ${part.part_number}`, { etag });
    }
  }
}

async function completeUpload() {
  if (!state.upload) {
    throw new Error("Start an upload first.");
  }
  if (state.uploadedParts.length === 0) {
    throw new Error("Upload at least one part before completing.");
  }

  const payload = {
    key: state.upload.key,
    upload_id: state.upload.upload_id,
    parts: state.uploadedParts,
  };

  log("Completing multipart upload", payload);
  const response = await requestJson("/s3/multipart/complete", payload);
  state.completed = true;
  log("Multipart upload completed", response);
  syncUi();
}

async function abortUpload() {
  if (!state.upload) {
    throw new Error("No active upload to abort.");
  }

  const payload = {
    key: state.upload.key,
    upload_id: state.upload.upload_id,
  };

  log("Aborting multipart upload", payload);
  const response = await requestJson("/s3/multipart/abort", payload);
  log("Multipart upload aborted", response);
  resetState({ keepFile: true });
}

async function runWithUi(action) {
  try {
    setBusy(true);
    await action();
  } catch (error) {
    log("Error", { message: error instanceof Error ? error.message : String(error) });
    alert(error instanceof Error ? error.message : String(error));
  } finally {
    setBusy(false);
  }
}

elements.fileInput.addEventListener("change", () => {
  resetState({ keepFile: true });
  state.file = elements.fileInput.files?.[0] ?? null;
  syncUi();
});

elements.startBtn.addEventListener("click", () => runWithUi(startUpload));
elements.uploadBtn.addEventListener("click", () => runWithUi(uploadAllParts));
elements.completeBtn.addEventListener("click", () => runWithUi(completeUpload));
elements.abortBtn.addEventListener("click", () => runWithUi(abortUpload));
elements.runBtn.addEventListener("click", () =>
  runWithUi(async () => {
    await startUpload();
    await uploadAllParts();
    await completeUpload();
  }),
);
elements.resetBtn.addEventListener("click", () => {
  elements.logOutput.textContent = "";
  resetState({ keepFile: false });
});

resetState({ keepFile: true });
