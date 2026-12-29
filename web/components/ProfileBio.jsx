"use client";

import Link from "next/link";
import { queryPath } from "./client";
import { bioParts } from "./profile-bio.mjs";

export { safeSite } from "./profile-bio.mjs";

const linkStyle = "relative text-link hover:underline";

export default function ProfileBio({ author, onNavigate }) {
  return bioParts(author).map((part, index) => {
    if (typeof part === "string") return part;
    if (part.href)
      return (
        <a
          key={index}
          className={linkStyle}
          href={part.href}
          target="_blank"
          rel="noopener noreferrer"
          onClick={(event) => event.stopPropagation()}
        >
          {part.label}
        </a>
      );
    return (
      <Link
        key={index}
        className={linkStyle}
        href={
          part.mention
            ? "/authors/" + encodeURIComponent(part.mention)
            : queryPath("/search", { q: part.topic })
        }
        prefetch={false}
        onClick={(event) => {
          event.stopPropagation();
          onNavigate?.();
        }}
      >
        {part.label}
      </Link>
    );
  });
}
