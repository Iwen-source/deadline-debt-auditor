import axios from 'axios'
import axiosRetry from 'axios-retry'

const service = axios.create({
  baseURL: 'http://localhost:8080/api',
  timeout: 10000
})

axiosRetry(service, {
  retries: 1
})

service.get('/orders/1')
service.post('/orders', {})

export default service
