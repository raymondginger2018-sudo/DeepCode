import React from "react";
import { Text, type TextProps } from "ink";
import Gradient from "ink-gradient";

export const ThemedGradient: React.FC<TextProps> = ({ children, ...props }) => {
  // HKUDS cyan → deep blue, matching the lab wordmark.
  const gradient = ["#67e8f9", "#22d3ee", "#0ea5e9", "#0369a1"];

  if (gradient && gradient.length >= 2) {
    return (
      <Gradient colors={gradient}>
        <Text {...props}>{children}</Text>
      </Gradient>
    );
  }

  if (gradient && gradient.length === 1) {
    return (
      <Text color={gradient[0]} {...props}>
        {children}
      </Text>
    );
  }

  // Fallback to accent color if no gradient
  return (
    <Text color="yellow" {...props}>
      {children}
    </Text>
  );
};
