"use client";

import { addCollection, Icon as OfflineIcon } from "@iconify/react/offline";
import collection from "@iconify-json/lucide/icons.json";

addCollection(collection);
addCollection({
  prefix: "archive",
  width: 24,
  height: 24,
  icons: {
    lock: {
      body: '<path fill="currentColor" fill-rule="evenodd" d="M5.5 10V7.5a6.5 6.5 0 1 1 13 0V10h.5a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2zm2.5 0h8V7.5a4 4 0 0 0-8 0z"/>',
    },
    pin: {
      body: '<path fill="currentColor" d="M6 2h12a1 1 0 0 1 .6 1.8L17 5v5l3.2 3.2c.7.7.2 1.8-.7 1.8H13v5l-1 3-1-3v-5H4.5c-.9 0-1.4-1.1-.7-1.8L7 10V5L5.4 3.8A1 1 0 0 1 6 2Z"/>',
    },
    box: {
      body: '<path fill="currentColor" fill-rule="evenodd" d="M1 3h22v5H1zm2 7h18v9q0 2-2 2H5q-2 0-2-2zm5 3v2h8v-2z"/>',
    },
    home: {
      body: '<path fill="currentColor" d="M2 10a2 2 0 0 1 .8-1.6l8-6a2 2 0 0 1 2.4 0l8 6A2 2 0 0 1 22 10v10a2 2 0 0 1-2 2h-5v-7a3 3 0 0 0-6 0v7H4a2 2 0 0 1-2-2z"/>',
    },
  },
});

export default function Icon({ icon, size = 20, ...props }) {
  return (
    <OfflineIcon
      icon={icon}
      width={size}
      height={size}
      aria-hidden="true"
      className="shrink-0"
      {...props}
    />
  );
}
