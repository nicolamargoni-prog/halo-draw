export async function handler(event) {
  if (event.httpMethod !== "POST") {
    return { statusCode: 405, body: "Method Not Allowed" };
  }

  const token = process.env.GITHUB_TOKEN;
  if (!token) {
    return { statusCode: 500, body: "GITHUB_TOKEN mancante su Netlify" };
  }

  const url =
    "https://api.github.com/repos/nicolamargoni-prog/halo-draw/actions/workflows/sync_to_sheet.yml/dispatches";

  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main" }),
  });

  if (!resp.ok) {
    const errText = await resp.text();
    return { statusCode: resp.status, body: errText };
  }

  return {
    statusCode: 200,
    body: JSON.stringify({ ok: true, message: "Sync avviato su GitHub Actions" }),
  };
}
