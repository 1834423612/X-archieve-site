"use client";

import { addCollection, Icon as OfflineIcon } from "@iconify/react/offline";
import collection from "@iconify-json/lucide/icons.json";

addCollection(collection);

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
