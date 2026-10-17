// Stands in for the `server-only` package under Vitest. Next.js enforces the real
// one at build time; here the modules that import it are exercised on the server
// anyway, so the guard has nothing to guard against.
export {};
