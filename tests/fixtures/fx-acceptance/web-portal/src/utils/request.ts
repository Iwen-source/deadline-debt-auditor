import axios from 'axios'
import axiosRetry from 'axios-retry'

const api = axios.create({
  baseURL: 'http://localhost:8080/api',
  timeout: 10000
})

axiosRetry(api, {
  retries: 1,
  retryDelay: () => 0,
  shouldResetTimeout: true
})

api.get('/orders/1')

export default api
