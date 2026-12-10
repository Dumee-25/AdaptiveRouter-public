import type { Metadata } from "next";
import type { ReactNode } from "react";

import "./globals.css";
import "./console.css";

export const metadata: Metadata = {
  title: "Tenax",
  description: "Tenax: intelligent AI model routing gateway",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
