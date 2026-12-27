import type { NextConfig } from "next";

// The browser only talks to the backoffice; Next.js proxies API calls to the
// FastAPI service. This avoids CORS and works behind port forwarding (Codespaces).
const API_INTERNAL_URL = process.env.API_INTERNAL_URL ?? "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  async rewrites() {
    return [
      { source: "/api/incidents/:path*", destination: `${API_INTERNAL_URL}/api/incidents/:path*` },
      // The API serves suppliers at /suppliers; the /api prefix keeps the /suppliers page free.
      { source: "/api/suppliers", destination: `${API_INTERNAL_URL}/suppliers` },
      { source: "/api/suppliers/:path*", destination: `${API_INTERNAL_URL}/suppliers/:path*` },
      // Same idea for accounts: /api keeps /login, /register and /account free for pages.
      { source: "/api/auth/:path*", destination: `${API_INTERNAL_URL}/auth/:path*` },
      { source: "/api/users", destination: `${API_INTERNAL_URL}/users` },
      { source: "/api/users/:path*", destination: `${API_INTERNAL_URL}/users/:path*` },
      // Fallback when NEXT_PUBLIC_INVENTORY_API_URL is not set: same-origin, no CORS.
      { source: "/api/inventory/:path*", destination: `${API_INTERNAL_URL}/inventory/:path*` },
      { source: "/api/reporting/:path*", destination: `${API_INTERNAL_URL}/reporting/:path*` },
      { source: "/api/profiles/:path*", destination: `${API_INTERNAL_URL}/profiles/:path*` },
    ];
  },
};
export default nextConfig;
