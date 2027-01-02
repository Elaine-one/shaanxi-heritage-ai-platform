// 裁片和关节使用静坐原稿的坐标。眼睑在头部局部坐标内闭合，尾根藏在后腿后面。
const SIZE = 1254;
const tail = new Path2D('M962 300 H1254 V992 L1014 928 L870 812 L910 761 L998 590 L920 519 L928 462 L940 419 Z');
const torso = new Path2D('M90 675 H884 L916 790 Q998 814 1053 950 L1150 1010 V1254 H90 Z');
const head = new Path2D('M0 0 H960 V338 L940 419 L928 462 L925 527 L825 600 L773 611 C650 667 425 675 300 657 H0 Z');
const neck = new Path2D('M319 678 Q348 559 439 540 H716 L791 616 L829 678 Z');
const eyes = [
    { shape: new Path2D('M356 445 C355 378 482 356 516 466 Q462 476 414 482 Q362 486 356 445Z'),
        x: 455, y: 432, offset: -25, radius: 55, angle: -.14, width: 86 },
    { shape: new Path2D('M688 430 C652 331 778 282 797 364 Q806 404 761 414 Z'),
        x: 712, y: 382, offset: 27, radius: 55, angle: -.4, width: 72 }
];

function look(ctx, image, eye, dx, dy, blink) {
    ctx.save();
    ctx.clip(eye.shape);
    const { x, y, radius } = eye;
    // 保留原图虹膜和高光，移动时只补出眼白，眼眶不跟着漂移。
    const white = ctx.createLinearGradient(0, y - 52, 0, y + 55);
    white.addColorStop(0, '#ac704a');
    white.addColorStop(.46, '#ffead4');
    white.addColorStop(1, '#e8bd96');
    ctx.fillStyle = white;
    ctx.fillRect(x - 110, y - 80, 220, 160);
    ctx.beginPath();
    ctx.arc(x + dx, y + dy, radius, 0, 2 * Math.PI);
    ctx.clip();
    ctx.drawImage(image, dx, dy, SIZE, SIZE);
    ctx.restore();

    if (blink <= 0) return;
    ctx.save();
    ctx.translate(x + eye.offset, y);
    ctx.rotate(eye.angle);
    ctx.save();
    const r = eye.width;
    const lid = ctx.createLinearGradient(0, -58, 0, 53);
    lid.addColorStop(0, '#99502b55');
    lid.addColorStop(.5, '#ffd6a233');
    lid.addColorStop(1, '#ff8123ee');
    ctx.beginPath();
    ctx.ellipse(0, 6, r + 22, 72, 0, 0, Math.PI * 2);
    ctx.clip();
    // 上眼睑先落下，闭眼时留一条带笑的弧线。
    const line = 12 - 99 * (1 - blink);
    ctx.beginPath();
    ctx.moveTo(-110, -90);
    ctx.lineTo(-110, line + 32);
    ctx.quadraticCurveTo(0, line - 52, 110, line + 30);
    ctx.lineTo(110, -90);
    ctx.closePath();
    // 同一绕序让上下眼睑相交时仍完全遮住瞳孔。
    ctx.rect(-110, 80, 220, -87 * blink);
    ctx.clip();
    const unit = image.naturalWidth / SIZE;
    ctx.drawImage(image, 465 * unit, 553 * unit, 188 * unit, 95 * unit, -110, -72, 220, 152);
    ctx.fillStyle = lid;
    ctx.fillRect(-110, -72, 220, 152);
    ctx.restore();
    ctx.globalAlpha = Math.min(1, blink * 2.4);
    ctx.beginPath();
    ctx.moveTo(-r, line + 16);
    ctx.quadraticCurveTo(0, line - 46, r, line + 12);
    ctx.quadraticCurveTo(0, line - 15, -r, line + 16);
    ctx.fillStyle = '#431e11';
    ctx.fill();
    ctx.restore();
}

function paint(ctx, image, time, x, y, attention, blink, wag) {
    const breath = Math.sin(time * 1.83 + .18 * Math.sin(time));
    const angle = .054 + .04 * Math.sin(time * 1.33) + (.08 + x * .105) * attention;
    const sway = .046 + .078 * Math.sin(time * 2.16) + .075 * wag * Math.sin(time * 7);
    const scale = ctx.canvas.width / (SIZE * 1.2);
    ctx.setTransform(scale, 0, 0, scale, SIZE * .1 * scale, SIZE * .1 * scale);
    ctx.clearRect(-SIZE * .1, -SIZE * .1, SIZE * 1.2, SIZE * 1.2);

    ctx.save();
    ctx.translate(951, 862);
    ctx.rotate(sway);
    ctx.translate(-951, -862);
    ctx.clip(tail);
    ctx.drawImage(image, 0, 0, SIZE, SIZE);
    ctx.restore();

    ctx.save();
    ctx.translate(550, 1238);
    ctx.scale(1 + breath * .005, 1 + breath * .014 + .018 * attention);
    ctx.translate(-550, -1238);
    // 沿肩线延伸原画的绒毛和项圈，阴影往肩部渐隐。
    ctx.save();
    ctx.clip(neck);
    // 分别沿两侧的编绳方向反射，接缝位于胸前的浅色绒毛里。
    for (const side of [-1, 1]) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(551, 540, side * 280, 138);
        ctx.clip();
        ctx.translate(0, 675);
        ctx.transform(1, 0, side * 3.5, -1.84, 0, 0);
        ctx.drawImage(image, 0, -675, SIZE, SIZE);
        ctx.restore();
    }
    const shade = ctx.createLinearGradient(0, 594, 0, 672);
    shade.addColorStop(0, '#411305b0');
    shade.addColorStop(1, '#41130500');
    ctx.fillStyle = shade;
    ctx.fillRect(319, 540, 510, 138);
    ctx.restore();
    ctx.clip(torso);
    ctx.drawImage(image, 0, 0, SIZE, SIZE);
    ctx.restore();

    ctx.save();
    ctx.translate(542 + 26 * x, 548 - 12 * breath - 15 * attention + 21 * y);
    ctx.rotate(angle);
    ctx.translate(-542, -548);
    ctx.clip(head);
    ctx.drawImage(image, 0, 0, SIZE, SIZE);
    for (const eye of eyes) look(ctx, image, eye, x * 18 + eye.offset * .48, y * 12, blink);
    ctx.restore();
}

export async function mountTiger(host, launcher, reducedMotion) {
    if (!window.Path2D || !window.IntersectionObserver) return;
    const image = launcher.querySelector('img');
    await image.decode();
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    canvas.width = canvas.height = matchMedia('(max-width: 480px)').matches ? 288 : 432;
    canvas.hidden = true;
    image.after(canvas);

    let visible = false;
    let frame = 0, timer = 0, last = 0, time = 0;
    let nextBlink = 1.6, nextWag = 0;
    let x = 0, y = 0, attention = 0;
    let pointer = null, pending = null;
    const limit = value => Math.max(-1, Math.min(1, value));

    function draw(now) {
        const dt = Math.min(.09, (now - last) / 1000);
        last = now;
        time += dt;
        if (pending) {
            const rect = launcher.getBoundingClientRect();
            const ax = (pending.x - rect.left) / rect.width - .5;
            const ay = (pending.y - rect.top) / rect.height - .5;
            pointer = Math.hypot(ax, ay) < 1.55 ? { x: limit(ax * 1.75), y: limit(ay * 1.75) } : null;
            pending = null;
        }
        const greeting = host.hasAttribute('data-greeting');
        const follow = 1 - Math.exp(-dt * 8);
        const target = pointer || { x: .28 * Math.sin(time * .85), y: -.18 + .13 * Math.sin(time * 1.7) };
        x += (target.x - x) * follow;
        y += (target.y - y) * follow;
        attention += (Number(Boolean(pointer || greeting)) - attention) * follow;

        const since = time - nextBlink;
        const blink = Math.max(0, Math.min(1, since / .085, (.235 - since) / .12));
        if (since > .24) nextBlink = time + 2.7 + Math.random() * 3.1;
        const wag = time > nextWag ? Math.sin((time - nextWag) * Math.PI / 2) : 0;
        if (time - nextWag > 2) nextWag = time + 4 + Math.random() * 4;
        paint(ctx, image, time, x, y, attention, blink, wag);
        if (canvas.hidden) {
            image.hidden = true;
            canvas.hidden = false;
        }
        // 待机降低刷新频率，眨眼和指针跟随时恢复细分采样。
        const wait = since > -.1 && since < .24 ? 0 : attention > .02 || wag > 0 ? 20 : 56;
        timer = setTimeout(() => { frame = requestAnimationFrame(draw); }, wait);
    }

    function track(event) {
        if (event.pointerType !== 'mouse') return;
        pending = { x: event.clientX, y: event.clientY };
    }
    function forget() { pending = pointer = null; }
    function sync() {
        clearTimeout(timer);
        cancelAnimationFrame(frame);
        forget();
        const active = visible && !document.hidden && !reducedMotion.matches;
        if (active) {
            document.addEventListener('pointermove', track, { passive: true });
            document.documentElement.addEventListener('pointerleave', forget);
            frame = requestAnimationFrame(draw);
        } else {
            document.removeEventListener('pointermove', track);
            document.documentElement.removeEventListener('pointerleave', forget);
            canvas.hidden = true;
            image.hidden = false;
        }
    }
    const observer = new IntersectionObserver(([entry]) => {
        visible = entry.isIntersecting;
        sync();
    });
    // 贴边时入口仍可见，只有移出屏幕的完整角色需要停绘。
    observer.observe(image.parentElement);
    document.addEventListener('visibilitychange', sync);
    reducedMotion.addEventListener('change', sync);
}
