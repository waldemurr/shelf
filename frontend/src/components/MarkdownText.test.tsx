import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import MarkdownText from "./MarkdownText";

/** R12: the sanitizer policy is the feature — every case here is a regression
 * guard against LLM-originated content escaping into raw HTML. */

describe("MarkdownText", () => {
  it("strips raw <script> and onerror payloads", () => {
    const { container } = render(
      <MarkdownText text={'hello <script>alert(1)</script> <img src=x onerror="alert(2)">'} />,
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    // the harmless text survives
    expect(screen.getByText(/hello/)).toBeTruthy();
  });

  it("renders links as safe http links with noopener", () => {
    render(<MarkdownText text={"[Свежее молоко](https://example.com/a)"} />);
    const a = screen.getByText("Свежее молоко") as HTMLAnchorElement;
    expect(a.getAttribute("href")).toBe("https://example.com/a");
    expect(a.getAttribute("target")).toBe("_blank");
    expect(a.getAttribute("rel")).toContain("noopener");
    expect(a.getAttribute("rel")).toContain("noreferrer");
  });

  it("blocks javascript: URLs in links", () => {
    const { container } = render(<MarkdownText text={"[x](javascript:alert(1))"} />);
    const a = container.querySelector("a");
    // the sanitizer drops the whole href attribute (anchor degrades to text) —
    // nothing that could execute may survive
    expect(a?.getAttribute("href")).toBeNull();
    expect(container.innerHTML.toLowerCase()).not.toContain("javascript:");
  });

  it("does not render images (no untrusted remote content)", () => {
    const { container } = render(<MarkdownText text={"![x](https://example.com/i.png)"} />);
    expect(container.querySelector("img")).toBeNull();
  });

  it("renders GFM tables", () => {
    render(<MarkdownText text={"| a | b |\n| - | - |\n| 1 | 2 |"} />);
    expect(screen.getByRole("table")).toBeTruthy();
    expect(screen.getByText("1")).toBeTruthy();
    expect(screen.getByText("2")).toBeTruthy();
  });

  it("renders headings, lists and bold", () => {
    render(<MarkdownText text={"## Заголовок\n- пункт **жирный**"} />);
    expect(screen.getByRole("heading", { name: "Заголовок" })).toBeTruthy();
    const li = screen.getByRole("listitem");
    expect(li.textContent).toContain("пункт");
    expect(li.querySelector("strong")).not.toBeNull();
  });

  it("leaves plain text unchanged (no wrapper noise)", () => {
    const { container } = render(<MarkdownText text={"Просто текст, 12 руб/кг"} />);
    expect(container.textContent).toBe("Просто текст, 12 руб/кг");
    expect(container.querySelector("script")).toBeNull();
  });

  it("renders nothing for empty text", () => {
    const { container } = render(<MarkdownText text="" />);
    expect(container.querySelector(".markdown-text")).toBeNull();
  });
});
