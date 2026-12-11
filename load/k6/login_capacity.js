// Sức chứa đăng nhập: tải đến cố định RATE lượt/giây trong DURATION, mỗi lượt gửi đúng một
// POST /auth/login (không thử lại). Dùng để đo độ trễ và số lượt thành công mỗi giây ở từng mức tải.
//
//   k6 run -e BASE_URL=http://127.0.0.1:8080/api/v1 -e STUDENT_PASSWORD=... -e RATE=40 load/k6/login_capacity.js
//
// Mỗi lượt dùng một mã sinh viên khác (SV00001.. quay vòng trong STUDENTS), giống sinh viên đăng nhập một lần.
// Lượt nhận 503 có Retry-After là LOGIN_BUSY (vách ngăn từ chối), được đếm riêng, không tính là lỗi hệ thống.
import http from 'k6/http';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://127.0.0.1:8080/api/v1';
const PASSWORD = __ENV.STUDENT_PASSWORD || 'password123';
const RATE = parseInt(__ENV.RATE || '40', 10);
const DURATION = __ENV.DURATION || '60s';
const STUDENTS = parseInt(__ENV.STUDENTS || '10000', 10);
const OFFSET = parseInt(__ENV.ACCOUNT_OFFSET || '0', 10);
const MAX_VUS = parseInt(__ENV.MAX_VUS || String(Math.min(8000, RATE * 70)), 10);

const loginOk = new Counter('login_ok');
const loginBusy = new Counter('login_busy');
const loginTimeout = new Counter('login_timeout');
const loginError = new Counter('login_error');

export const options = {
  discardResponseBodies: true,
  scenarios: {
    login_capacity: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: Math.min(MAX_VUS, Math.max(10, RATE * 2)),
      maxVUs: MAX_VUS,
      // Cho các lượt đang chờ chạy hết thời hạn 60 s của k6 thay vì bị cắt giữa chừng.
      gracefulStop: '65s',
    },
  },
};

function code(index) {
  return 'SV' + String((index % STUDENTS) + 1).padStart(5, '0');
}

export default function () {
  const res = http.post(`${BASE_URL}/auth/login`,
    JSON.stringify({ code: code(OFFSET + exec.scenario.iterationInTest), password: PASSWORD }),
    { headers: { 'Content-Type': 'application/json' } });
  if (res.status === 200) loginOk.add(1);
  else if (res.status === 503 && res.headers['Retry-After']) loginBusy.add(1);
  else if (res.status === 0) loginTimeout.add(1);
  else loginError.add(1);
}
