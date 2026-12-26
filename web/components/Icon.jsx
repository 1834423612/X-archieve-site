"use client";

import { addCollection, Icon as OfflineIcon } from "@iconify/react/offline";
import collection from "@iconify-json/lucide/icons.json";

addCollection(collection);
addCollection({
  prefix: "archive",
  width: 24,
  height: 24,
  icons: {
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
