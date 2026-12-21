import type { ReactNode } from "react";
import { Header } from "@/components/header";
import { Footer } from "@/components/footer";
import { RenderTimeProvider } from "@/components/render-time";

export default function Layout({ children }: { children: ReactNode }) {
  return (
    <div className="hail-public hail-costs">
      <Header />
      <main>
        <RenderTimeProvider value={Date.now()}>{children}</RenderTimeProvider>
        <p className="wrap costs-license">
          Hail costs · CC-BY-4.0 ·{" "}
          <a href="https://github.com/hail-hq/hail/tree/main/costs">
            Dataset source
          </a>
        </p>
      </main>
      <Footer />
    </div>
  );
}
