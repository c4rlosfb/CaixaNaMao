/* Fluxo OAuth 2.0 Authorization Code + PKCE (S256) com Web Crypto API nativa (Issue #64)
 * Zero dependencias externas / zero Node em runtime.
 */

const PKCE_STORAGE_KEY = "caixanamao_oauth_pkce_v1";

function bytesParaBase64Url(bytes) {
  let binario = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binario += String.fromCharCode(bytes[i]);
  }
  return btoa(binario).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function gerarCodeVerifier(tamanhoBytes = 48) {
  const bytes = new Uint8Array(tamanhoBytes);
  crypto.getRandomValues(bytes);
  return bytesParaBase64Url(bytes);
}

export async function gerarCodeChallengeS256(codeVerifier) {
  if (!crypto?.subtle?.digest) {
    throw new Error(
      "Web Crypto API indisponivel neste contexto. Acesse o PWA via HTTPS ou localhost para usar OAuth 2.0 + PKCE."
    );
  }
  const dados = new TextEncoder().encode(codeVerifier);
  const hash = await crypto.subtle.digest("SHA-256", dados);
  return bytesParaBase64Url(new Uint8Array(hash));
}

export function obterRedirectUriAtual() {
  return `${window.location.origin}${window.location.pathname}`;
}

export function salvarEstadoPkce({ provider, codeVerifier, state, redirectUri }) {
  const payload = {
    provider,
    codeVerifier,
    state: state || null,
    redirectUri: redirectUri || obterRedirectUriAtual(),
    criadoEm: Date.now(),
  };
  sessionStorage.setItem(PKCE_STORAGE_KEY, JSON.stringify(payload));
}

const PKCE_TTL_MS = 10 * 60 * 1000; // 10 minutos

export function lerEstadoPkce() {
  try {
    const bruto = sessionStorage.getItem(PKCE_STORAGE_KEY);
    if (!bruto) return null;
    const parsed = JSON.parse(bruto);
    if (!parsed || typeof parsed.criadoEm !== "number" || Date.now() - parsed.criadoEm > PKCE_TTL_MS) {
      limparEstadoPkce();
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

export function limparEstadoPkce() {
  try {
    sessionStorage.removeItem(PKCE_STORAGE_KEY);
  } catch {
    // ignore
  }
}

export function decodificarClaimsJwt(token) {
  if (!token || typeof token !== "string") return {};
  const partes = token.split(".");
  if (partes.length < 2) return {};
  try {
    const base64 = partes[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
    const json = decodeURIComponent(
      atob(padded)
        .split("")
        .map((c) => `%${c.charCodeAt(0).toString(16).padStart(2, "0")}`)
        .join("")
    );
    return JSON.parse(json);
  } catch {
    return {};
  }
}

export function formatarProvedorOAuth(provider) {
  const p = String(provider || "").toLowerCase();
  if (p === "google") return "Google";
  if (p === "github") return "GitHub";
  return provider ? String(provider) : "OAuth 2.0";
}
