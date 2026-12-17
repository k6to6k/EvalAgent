import { createRoot } from "react-dom/client";
import { HashRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App } from "./App";
import { EmbeddedDemo } from "./EmbeddedDemo";
import "./styles.css";

const client = new QueryClient({
  defaultOptions: {
    queries: { retry: false, staleTime: 5000, refetchOnWindowFocus: true },
  },
});
const root = createRoot(document.getElementById("root")!);
const isolatedPreview = window.self !== window.top && window.origin === "null";

root.render(isolatedPreview ? (
  <EmbeddedDemo />
) : (
  <QueryClientProvider client={client}>
    <HashRouter>
      <App />
    </HashRouter>
  </QueryClientProvider>
));
