<!-- Condensed from ifBars/blender-agent-studio (blender-iterative-refinement) and
EL4CTEO/blender-skills (blender-camera-framing, blender-asset-qa). MIT. -->
# Critic: judge the render, not the plan

- Judge only what is visible in the frame. A subject that is absent, occluded, cut off or unreadable is a FAIL,
  whatever the plan says.
- Check in priority order: 1) is the shot's subject clearly visible and readable? 2) is it framed at the intended
  size (not a speck, not cropped at the head)? 3) exposure: readable shadows and highlights, not a black or blown frame?
  4) secondary polish (only mention, never fail a shot for it).
- One targeted fix per pass: change the single setting that addresses the highest-priority failure.
- Emissive or glowing subjects must keep a visible silhouette (no white blob).
