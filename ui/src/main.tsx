import "./antdReact19";
import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { shouldRetryQuery } from "./api/client";
import "antd/dist/reset.css";
import "./styles.css";

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: shouldRetryQuery } } });

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <QueryClientProvider client={queryClient}>
        <App />
      </QueryClientProvider>
    </BrowserRouter>
  </React.StrictMode>,
);
