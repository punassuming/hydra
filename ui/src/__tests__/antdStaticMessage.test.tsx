import { act, screen } from "@testing-library/react";
import { unmount } from "@rc-component/util";
import { ConfigProvider, message } from "antd";
import { describe, expect, it } from "vitest";

// Keep a real static message smoke test: component tests can pass even if the
// notifications used by AuthPrompt, HeaderSettings, Admin, etc. stop rendering.
describe("antd static message API on React 19", () => {
  it("renders message.success / message.error into the document", async () => {
    let holder: DocumentFragment | undefined;
    // Ant Design mounts static messages in a separate React root on a detached
    // fragment. message.destroy() only starts removing notices, not that root.
    // Capture the fragment via Ant Design's public static holder wrapper, then
    // use the same renderer's unmount while jsdom is still installed.
    ConfigProvider.config({
      holderRender: (children) => (
        <div ref={(element) => {
          const parent = element?.parentNode;
          if (parent instanceof DocumentFragment) holder = parent;
        }}>
          {children}
        </div>
      ),
    });
    try {
      await act(async () => {
        message.success("Token saved for domain prod");
        message.error("Domain token required");
      });
      expect(holder).toBeInstanceOf(DocumentFragment);
      expect(await screen.findByText("Token saved for domain prod")).toBeInTheDocument();
      expect(await screen.findByText("Domain token required")).toBeInTheDocument();
    } finally {
      ConfigProvider.config({ holderRender: undefined });
      await act(async () => {
        if (holder) await unmount(holder);
      });
    }
    expect(screen.queryByText("Token saved for domain prod")).not.toBeInTheDocument();
    expect(screen.queryByText("Domain token required")).not.toBeInTheDocument();
  });
});
