import React, { useEffect, useRef } from 'react';

interface RadarProps {
  currentMultiplier: number;
  targetMultiplier: number;
  isLocked: boolean;
  status: 'STANDBY' | 'LOCKED' | 'DESTROYED' | 'ESCAPED';
  panel: 1 | 2;
  step?: number;
}

export const F35TacticalRadar: React.FC<RadarProps> = ({
  currentMultiplier,
  targetMultiplier,
  isLocked,
  status,
  panel,
  step = 0
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    let animId: number;
    let sweepAngle = 0;

    const render = () => {
      const width = canvas.width;
      const height = canvas.height;
      ctx.clearRect(0, 0, width, height);

      const centerX = width / 2;
      const centerY = height / 2;
      const radius = Math.min(centerX, centerY) - 20;

      // 1. Radar Grid & Range Rings
      ctx.save();
      ctx.strokeStyle = '#00d4ff20';
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 6]);

      [0.25, 0.5, 0.75, 1.0].forEach((fraction) => {
        ctx.beginPath();
        ctx.arc(centerX, centerY, radius * fraction, 0, Math.PI * 2);
        ctx.stroke();
      });

      // Crosshair Axes
      ctx.setLineDash([]);
      ctx.strokeStyle = '#00d4ff30';
      ctx.beginPath();
      ctx.moveTo(centerX - radius, centerY);
      ctx.lineTo(centerX + radius, centerY);
      ctx.moveTo(centerX, centerY - radius);
      ctx.lineTo(centerX, centerY + radius);
      ctx.stroke();

      // Azimuth Bearing Ticks
      for (let i = 0; i < 360; i += 30) {
        const rad = (i * Math.PI) / 180;
        const x1 = centerX + Math.cos(rad) * (radius - 5);
        const y1 = centerY + Math.sin(rad) * (radius - 5);
        const x2 = centerX + Math.cos(rad) * radius;
        const y2 = centerY + Math.sin(rad) * radius;
        ctx.strokeStyle = i % 90 === 0 ? '#00d4ff80' : '#00d4ff35';
        ctx.lineWidth = i % 90 === 0 ? 2 : 1;
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.lineTo(x2, y2);
        ctx.stroke();
      }

      // 2. Rotating Sweeper Beam
      sweepAngle = (sweepAngle + 0.035) % (Math.PI * 2);
      const gradient = ctx.createRadialGradient(centerX, centerY, 5, centerX, centerY, radius);
      gradient.addColorStop(0, '#00d4ff05');
      gradient.addColorStop(1, '#00d4ff25');

      ctx.beginPath();
      ctx.moveTo(centerX, centerY);
      ctx.arc(centerX, centerY, radius, sweepAngle, sweepAngle + 0.35);
      ctx.closePath();
      ctx.fillStyle = gradient;
      ctx.fill();

      // Sweeper Leading Edge Line
      ctx.beginPath();
      ctx.moveTo(centerX, centerY);
      ctx.lineTo(centerX + Math.cos(sweepAngle + 0.35) * radius, centerY + Math.sin(sweepAngle + 0.35) * radius);
      ctx.strokeStyle = '#00d4ff90';
      ctx.lineWidth = 1.5;
      ctx.stroke();

      // 3. F-35 Centered Vector Icon (Blue Force)
      ctx.save();
      ctx.translate(centerX, centerY);
      ctx.strokeStyle = '#00d4ff';
      ctx.fillStyle = '#00d4ff40';
      ctx.lineWidth = 2;
      // Stealth jet diamond silhouette
      ctx.beginPath();
      ctx.moveTo(0, -18);
      ctx.lineTo(6, -6);
      ctx.lineTo(16, 8);
      ctx.lineTo(8, 12);
      ctx.lineTo(4, 9);
      ctx.lineTo(0, 14);
      ctx.lineTo(-4, 9);
      ctx.lineTo(-8, 12);
      ctx.lineTo(-16, 8);
      ctx.lineTo(-6, -6);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      ctx.restore();

      // 4. Aviator Target Plane Position (Red Force Target)
      // Multiplier moves target outward toward perimeter target ring
      const progress = Math.min(1.2, Math.max(0.1, (currentMultiplier - 1.0) / Math.max(0.1, targetMultiplier - 1.0)));
      const targetDist = radius * 0.78 * Math.min(1.1, progress);
      // Angle orbits smoothly or shifts
      const targetAngle = -Math.PI / 4 + Math.sin(Date.now() / 1500) * 0.15;
      const targetX = centerX + Math.cos(targetAngle) * targetDist;
      const targetY = centerY + Math.sin(targetAngle) * targetDist;

      // Draw Vector Lock Line from F-35 to Target
      if (isLocked || status === 'LOCKED' || status === 'DESTROYED') {
        ctx.beginPath();
        ctx.moveTo(centerX, centerY);
        ctx.lineTo(targetX, targetY);
        ctx.strokeStyle = status === 'DESTROYED' ? '#00ff88' : '#ffb800';
        ctx.lineWidth = status === 'DESTROYED' ? 2.5 : 1.8;
        ctx.setLineDash([6, 4]);
        ctx.stroke();
        ctx.setLineDash([]);
      }

      // Draw Target Lock Box / Reticle
      ctx.save();
      ctx.translate(targetX, targetY);
      const reticleColor =
        status === 'DESTROYED'
          ? '#00ff88'
          : status === 'ESCAPED'
          ? '#ff3b3b'
          : isLocked
          ? '#ffb800'
          : '#00d4ff';
      ctx.strokeStyle = reticleColor;
      ctx.lineWidth = 2;

      // Hexagonal / Square Lock Corners
      const boxSize = 16;
      ctx.strokeRect(-boxSize, -boxSize, boxSize * 2, boxSize * 2);

      // Target Cross Tick Marks
      ctx.beginPath();
      ctx.moveTo(0, -boxSize - 5);
      ctx.lineTo(0, -boxSize);
      ctx.moveTo(0, boxSize);
      ctx.lineTo(0, boxSize + 5);
      ctx.moveTo(-boxSize - 5, 0);
      ctx.lineTo(-boxSize, 0);
      ctx.moveTo(boxSize, 0);
      ctx.lineTo(boxSize + 5, 0);
      ctx.stroke();

      // Inner Red Aviator Target Biplane
      ctx.fillStyle = status === 'DESTROYED' ? '#00ff88' : '#ff3b3b';
      ctx.beginPath();
      ctx.arc(0, 0, 4, 0, Math.PI * 2);
      ctx.fill();

      // Multiplier Label Attached to Reticle
      ctx.fillStyle = reticleColor;
      ctx.font = 'bold 11px monospace';
      ctx.fillText(`${currentMultiplier.toFixed(2)}x`, 18, 4);

      if (status === 'DESTROYED') {
        // Explosion shockwave ring
        ctx.beginPath();
        const shockRadius = 18 + ((Date.now() / 25) % 35);
        ctx.arc(0, 0, shockRadius, 0, Math.PI * 2);
        ctx.strokeStyle = '#00ff8899';
        ctx.lineWidth = 2;
        ctx.stroke();
      }

      ctx.restore();

      // 5. Tactical Status HUD Overlay inside radar
      ctx.fillStyle = '#00d4ffbb';
      ctx.font = '10px monospace';
      ctx.fillText(`SYS: AN/APG-81 AESA`, 15, 20);
      ctx.fillText(`TGT RANGE: ${(currentMultiplier * 100).toFixed(0)}NM`, 15, 34);
      ctx.fillText(`C/O SOLN: ${targetMultiplier.toFixed(2)}x`, 15, 48);

      if (step > 0) {
        ctx.fillStyle = '#ffb800';
        ctx.fillText(`MARTINGALE LVL: ${step}`, width - 130, 20);
      }

      ctx.restore();
      animId = requestAnimationFrame(render);
    };

    render();

    return () => {
      cancelAnimationFrame(animId);
    };
  }, [currentMultiplier, targetMultiplier, isLocked, status, panel, step]);

  return (
    <div className="relative w-full h-full flex items-center justify-center overflow-hidden">
      <canvas
        ref={canvasRef}
        width={420}
        height={320}
        className="max-w-full h-auto drop-shadow-[0_0_20px_rgba(0,212,255,0.15)]"
      />
    </div>
  );
};
